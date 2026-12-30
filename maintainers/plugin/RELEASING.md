# Releasing the StarSling plugin

One plugin packages every skill under `skills/` for Claude's plugin directory
and for the ChatGPT and Codex directory. `build_plugin.py` makes it from a
commit. The `skills` CLI and `gh skill` installs don't use any of this.

| File | What it is |
|---|---|
| `plugin.json` | Name, version and description, shared by both directories |
| `openai-interface.json` | Extra listing fields for ChatGPT and Codex |
| `LISTING.md` | The plugin's README, which Claude's directory shows as the listing |
| `assets/icon.png` | Listing icon, 1024×1024 |

`name` is permanent once the plugin is listed. People type it, as in
`/starsling:ci-speedup`.

The plugin leaves out each skill's `tests/` and `evals/`, except the three
files in `KEPT` that a `SKILL.md` tells the agent to use. Its StarSling signup
links end in `?source=starsling-plugin`, so signups from the plugin can be
counted. Everything else in a skill ships unchanged.

## Before each release

1. Raise `version` in `plugin.json`.
2. If a skill now reads, runs or sends something new, update `LISTING.md`. The
   directories check the plugin against what it says.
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
