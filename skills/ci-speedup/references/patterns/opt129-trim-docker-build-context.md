---
pattern: OPT129
impact: MEDIUM
class: static
detector: docker-build-context
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml,Dockerfile,**/Dockerfile*,.dockerignore,**/.dockerignore'
fix_strategy: trim-docker-build-context
title_template: 'Docker build context includes .git or node_modules'
category: 3
detector_module: opt129_docker_build_context
---

# OPT129 — Docker build context includes .git or node_modules

**Anti-pattern**: A job runs `docker build`, `docker buildx build` or
`docker/build-push-action` on a local context directory. The Dockerfile copies
the whole context with `COPY .` or `ADD .`, and the `.dockerignore` the build
reads is missing or does not exclude `.git` and `node_modules`. The builder
receives those files before its first step runs, and the broad copy puts them
in the image, so any change to them invalidates the copied layer and every
layer after it.

**Detection heuristic**: Read the build's literal context and Dockerfile
(`context`, `file`, the step's effective working directory). The action must
name `context`: without it the action builds from the Git context, not the
checkout. Read `<Dockerfile>.dockerignore` beside the Dockerfile when it
exists, else `<context>/.dockerignore`. A directory counts only when an
earlier step in the job leaves it in the context: `.git` when the context is
the repository root of an `actions/checkout` without `path:`, and
`node_modules` when the context holds a `package.json` and an earlier npm,
pnpm, Yarn or Bun install ran in that directory. `.git`, `/.git/`, `**/.git`,
`.git/**` and an allowlist `*` all exclude it; a negation that could
re-include part of it leaves the build unclassified. Expressions, remote
contexts, `cd`/`pushd` before the build, `--target`, a `COPY --from` and copies
of named paths stay quiet.

The static match is an unsized observation. The finding is admitted with
measured evidence only from a captured log of a required check: BuildKit's
`#<n> transferring context: <size> <time>` line inside the matched build step,
at least three seconds and at least a tenth of that step's duration.

**Sizing**: Credit neither a wall-clock nor a runner-minute saving. The
measured transfer is the ceiling: the trimmed context still transfers the
files it keeps, so a paired build with the exclusions in place is needed to
size the change. The paired experiment harness is tracked in #603.

**Hand-off**: ci-speedup does not prescribe the change. The finding's prompt
hands the coding agent the build, the `.dockerignore` it reads, the broad copy
and any measured transfer. The agent checks which files the image and its
build steps really read (generated files, `.git` metadata used for version
stamps, vendored modules) before excluding anything, and compares the image's
contents and its existing tests before and after the change.

**References:** [Docker build context and `.dockerignore` files](https://docs.docker.com/build/concepts/context/)
(Docker Engine 28), including the `<Dockerfile>.dockerignore` lookup.

**Relations:** OPT4 covers a missing layer cache and OPT114 repeated npm
advisory lookups inside image layers. This pattern covers what the build sends
to the builder and copies into the image.

```json report-defaults-contract
{
  "docker-context-transfer-floor": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt129_docker_build_context.py:MIN_TRANSFER_S": 3,
      "detectors/opt129_docker_build_context.py:MIN_STEP_SHARE": 0.1
    }
  }
}
```
