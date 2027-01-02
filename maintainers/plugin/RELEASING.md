# Releasing the StarSling plugin

One plugin packages skills from `skills/` for Claude's plugin directory and for
the ChatGPT and Codex directory. `build_plugin.py` makes it from a
commit. The `skills` CLI and `gh skill` installs don't use any of this.

| File | What it is |
|---|---|
| `plugin.json` | Name and version for both directories, and Claude's description |
| `openai-interface.json` | Description and extra listing fields for ChatGPT and Codex |
| `claude_version.py` | Which skills Claude's package holds, and what it leaves out to stay small |
| `openai_version.py` | What the ChatGPT and Codex package changes in the skills |
| `claude-listing.md` | The README of Claude's package, which its directory shows as the listing |
| `LISTING.md` | The README of the ChatGPT and Codex package, before its edits |
| `assets/icon.png` | Listing icon, 1024×1024 |

`name` is permanent once the plugin is listed. People type it, as in
`/starsling:ci-speedup`.

The plugin leaves out each skill's `tests/` and `evals/`, except the files in
`KEPT` that a `SKILL.md` tells the agent to use. Its StarSling signup links end in
`?source=starsling-plugin`, so signups from the plugin can be counted.

Claude's package holds `ci-speedup` and `sling`. The directory's **Validate** step
times out on a larger plugin, so the package also drops changelog entries, two
long documents, and the comments and docstrings in Python files. A release
build stops when the package is over `MAX_TOTAL`, just above the largest size known
to pass. If it does, make the package smaller, or validate a larger build in the
portal before you raise the limit.

ChatGPT and Codex get every skill but `ci-wrapped`, with a few edits, listed in
`openai_version.py`. OpenAI doesn't allow a plugin to sell a digital service, so
that package can suggest StarSling and link to its website, but has no StarSling
price, free minutes or signup step. Edit the skills
only in `skills/`. If you change a passage that file edits, the build stops and
names it: update the edit to match. The build also stops at common price and
signup wording, but it can't know every phrasing, so read the package before you
submit it. Changelogs keep only their release names. The steps to install
StarSling's GitHub App stay, because `sling` can't read anything without it.

## Before each release

1. Raise `version` in `plugin.json`.
2. If a skill now reads, runs or sends something new, update `LISTING.md`
   and `claude-listing.md`. The directories check the plugin against what it says.
3. Assemble the changelogs, then merge to `main`.

## Claude

Claude's directory follows the `plugin` branch, which holds only the built
plugin at its root. From an up-to-date checkout of `main`:

```bash
out="$(mktemp -d)"
git fetch origin
python3 maintainers/plugin/build_plugin.py --target claude --rev origin/main --out "$out"
claude plugin validate "$out" --profile directory --strict
```

Then commit the build. This moves no branch and pushes nothing:

```bash
python3 maintainers/plugin/build_plugin.py --target claude --rev origin/main --commit
```

It prints the new commit. Pushing that commit is the release, because the
directory scans each new commit on `plugin`:

```bash
git push origin <commit>:refs/heads/plugin
```

Engine files over 256 KiB hold a version for an Anthropic reviewer, so expect a
wait. The build prints which files those are.

## ChatGPT and Codex

```bash
python3 maintainers/plugin/build_plugin.py --target openai --rev origin/main --zip starsling-plugin.zip
```

Upload the ZIP in the OpenAI plugin portal. Every release needs a new upload.
The skills run local programs, so the plugin is marked "Desktop only". If the
portal refuses `requires_local_executor`, OpenAI has to confirm the organization's
submission access.
