---
pattern: OPT126
impact: MEDIUM
class: data-driven
detector: personal-fork-actions
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: scope-actions-on-a-personal-fork
title_template: 'Active Actions workflows on a personal fork can consume compute'
category: 7
detector_module: opt126_personal_fork_actions
---

# OPT126 — Active Actions workflows on a personal fork can consume compute

## Detection

The repository is a personally owned fork, the repository Actions
permissions read confirms Actions are enabled, and the workflow is active.
Inspect its YAML for a schedule, a literal push branch absent from the fork's
readable branch list, a macOS, Windows or larger-runner job, or a deploy, release
or publish job with an environment or secret reference. A workflow with any of
these signals gets an uncredited configuration finding. Disabled or unreadable
Actions settings do not produce a finding.

## Fix recipe

Confirm what the fork owner uses. Consider disabling Actions on
the fork until CI is needed, disabling specific unwanted workflows, or
narrowing their triggers. Before turning CI on, review inherited triggers (and
Dependabot schedules), runner matrices, secrets and environments. Keep needed
checks and ask the owner before changing settings. Never copy secrets from the
parent to make an inherited deployment run.

## Sizing

When available, use this fork's own completed job timings and
30-day workflow volume from the runner-minute cost spine. Value known hosted
SKUs at GitHub list rates for the repository visibility, before plan minutes
and discounts. Unknown runners or visibility stay minutes-only.

When the workflow has no run history, a daily UTC schedule and a fully
resolved standard GitHub-hosted job set can bound scheduled usage. The model
assumes every scheduled run in 30 days starts all configured legs and each
takes its entire configured timeout (or GitHub's default). It excludes
reruns, pushes, and other triggers. Unknown schedules, runner or matrix
expressions, and reusable jobs without readable bounds stay unsized. Both
observed and modeled exposure stay outside savings totals until the fork owner
confirms which workflows or jobs are unnecessary.
