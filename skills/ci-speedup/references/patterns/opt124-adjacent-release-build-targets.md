---
pattern: OPT124
impact: MEDIUM
class: static
detector: adjacent-release-build-targets
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: batch-matching-release-build-targets
title_template: 'Adjacent build invocations differ only by target'
category: 8
detector_module: opt124_batch_release_build_targets
---

# OPT124 — Adjacent build invocations differ only by target

**Detection:** Two or more adjacent literal build steps in the same job, or a
single `&&` chain, select distinct targets using the same tool, options, shell
and working directory. Look for Cargo binary or package selectors, Go package
arguments with matching output directory and default binary names, and
literal .NET project paths. Leave the candidate unclassified when the commands
use shell substitutions, different environments or conditions, custom
output names, or flags whose effects are unknown.

**Fix recipe:** Preserve the original targets, build options, output layout
and failure behavior. Batch repeated `cargo build --release --bin <name>`
calls by repeating `--bin` on one invocation. Do the same for repeated
`-p` only after checking Cargo feature unification across the selected
packages. For Go mains with unique default names, pass the same package list
to `go build -o dist/` so the tool still writes executables to a directory.
For .NET, use a solution containing exactly the intended projects and build
configuration. `dotnet build` takes one project or solution path.

**Sizing:** Keep both savings uncredited until a paired run builds and
verifies the same artifacts with the same toolchain and cache condition. The
paired experiment harness is tracked in #603.

**References:** [Cargo 0.96 build options](https://doc.rust-lang.org/cargo/commands/cargo-build.html),
[Go 1.26 build output rules](https://pkg.go.dev/cmd/go#hdr-Compile_packages_and_dependencies),
[.NET SDK 10 build command](https://learn.microsoft.com/en-us/dotnet/core/tools/dotnet-build).

**Relations:** OPT85 covers repeated startup inside a step and can use runtime
evidence to size a ceiling. Here the workflow shows adjacent build invocations
with compatible arguments, but timing is unavailable from the static scan.
