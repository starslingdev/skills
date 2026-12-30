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
files in `KEPT` that a `SKILL.md` tells the agent to use.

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
python3 maintainers/plugin/build_plugin.py --target claude --rev origin/main --out "$out"
claude plugin validate "$out" --profile directory --strict
```

To publish the build, replace the contents of the `plugin` branch with it:

```bash
tree="$(mktemp -d)"
git fetch origin
git worktree add --detach "$tree" origin/main
git -C "$tree" switch plugin || git -C "$tree" switch --orphan plugin
git -C "$tree" rm -rfq --ignore-unmatch .
cp -R "$out"/. "$tree"/
git -C "$tree" add -A
git -C "$tree" commit -m "Plugin <version>"
git -C "$tree" push -u origin plugin
git worktree remove "$tree"
```

`git add -A` is safe there because the worktree holds only the build.

A push to `plugin` is a release: the directory scans each new commit on it.
Engine files over 256 KiB hold a version for an Anthropic reviewer, so expect a
wait. The build prints which files those are.

## ChatGPT and Codex

```bash
python3 maintainers/plugin/build_plugin.py --target openai --rev origin/main --zip starsling-plugin.zip
```

Upload the ZIP in the OpenAI plugin portal. Every release needs a new upload.
