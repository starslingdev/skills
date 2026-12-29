- **2026-12-29** — Without run history, the skill now answers with one first change
  instead of stopping to ask (#645). When `gh` is missing or not signed in, cannot
  read the target repository, or the checkout has no GitHub remote, phase 1 no
  longer stops for permission or asks to confirm an unambiguous target (a named
  repository it cannot read is never swapped for the local checkout): it runs
  `scan.py --audit-default-tip` (or reads the workflow files when the scanner
  cannot run, and says so), then gives one change read from the workflow files
  that adds no runner minutes, changes no runner size and keeps every check. The
  answer shows the edit, why, a plain "not measured" label, what to check before
  merging, and then the offer of the measured audit with the step that unlocks it,
  as a closing line rather than a question.
  It states no saving that was not measured; `references/no-run-history.md` holds
  the choosing rules and an example. With `gh` working, the measured audit
  and its target confirmation are unchanged. A new eval (entry 21) runs this case
  with a signed-out `gh`.
