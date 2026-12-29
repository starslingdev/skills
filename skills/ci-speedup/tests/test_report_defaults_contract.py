"""Keep the proposed report defaults tied to their engine constants."""

from __future__ import annotations

import ast
import functools
import json
import operator
import re
import shutil
from pathlib import Path

import pytest


SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
DOC = SKILL / "references" / "report-defaults.md"
PATTERN_DOCS = DOC.parent / "patterns"
_CONTRACT_FENCE = re.compile(r"```json report-defaults-contract\n(.*?)\n```", re.DOTALL)

REQUIRED_DECISIONS = {
    "pr-gate-sample-size", "pr-gate-eligibility", "pr-gate-span",
    "pr-candidate-pages", "config-era-boundary", "rolling-volume-window",
    "run-list-depth", "default-branch-push-cohort", "rendered-pole-count",
    "holds-up-threshold", "rare-presence-rule", "within-group-order",
    "needs-chain-handling", "bookkeeping-cutoff", "ranking-minimum-count",
    "gate-frequency-interval", "magnitude-noise-band", "bimodal-noise-band",
    "ten-percent-sizing-rules", "per-pattern-minimums", "saving-caps",
    "rendered-row-caps", "workflow-timing-depth", "required-suite-eligibility",
    "typical-floor-thresholds", "severity-cutoffs", "success-only-caveat",
    "minimum-timed-runs", "rare-push-lane", "lifecycle-minimum",
    "merge-queue-proof-thresholds", "timeout-recommendation-thresholds",
    "dependency-cache-floor", "cold-cache-miss-threshold",
    "cache-partial-miss-floor",
    "default-branch-batching-window",
    "ceiling-minimum-gates", "partial-majority-rule", "go-package-dominance",
    "go-fixed-wait-thresholds", "account-weekly-paired-minimum",
    "secondary-step-observations",
    "opt25-universal-housekeeping",
    "runner-minute-budget", "starsling-trial-floors", "raw-log-prefetch-window",
    "default-cache-budget", "opt97-dense-lookback",
    "rest-quota-budget", "required-check-ladder",
}

# Decisions the owner has approved, with the exact status line each section
# must carry. Every decision not listed here must still read "awaiting owner
# approval"; a listed one must carry its approval and not the pending status.
APPROVED_DECISIONS = {
    "go-package-dominance": "**Approval status:** owner-approved 2026-11-20 (60%).",
    "account-weekly-paired-minimum": "**Approval status:** owner-approved 2026-11-20 (5).",
    "runner-minute-budget": "**Approval status:** owner-approved 2026-11-21 (5%).",
    "opt25-universal-housekeeping": "**Approval status:** owner-approved 2026-11-21 (60 seconds).",
}

REQUIRED_VERIFIER_MIRRORS = {
    "verify_report.py:_VR_REQUIRED_LADDER_MAX_CHECKS",
    "verify_report.py:_VR_REQUIRED_LADDER_TIE_MIN_S",
    "verify_report.py:_VR_REQUIRED_LADDER_TIE_FRACTION",
    "verify_report.py:_VR_DEFAULT_MINUTE_BUDGET_PERCENT",
    "verify_report.py:_VR_GATE_SHORT_SAMPLE_DAYS",
    "verify_report.py:_VR_GATE_COVERAGE_ROWS_CAP",
    "verify_report.py:_VR_GATE_MIN_COUNT_FOR_RANKING",
    "verify_report.py:_VR_POLE_HOLDS_UP_MIN_COUNT",
    "verify_report.py:_VR_DEFAULT_BRANCH_PUSH_SAMPLE_MAX",
    "verify_report.py:_VR_RARE_PRESENCE_MIN_PR",
    "verify_report.py:_VR_RARE_PRESENCE_FRAC",
    "verify_report.py:_VR_POLE_RECUR_FLOOR",
    "verify_report.py:_VR_CHAIN_DIVERGENCE_PCT",
    "verify_report.py:_VR_AGG_GATE_TRIVIAL_S",
    "verify_report.py:_VR_TIER2_CAP",
    "verify_report.py:_VR_RUNNER_MINUTE_SPINE_CAP",
    "verify_report.py:_VR_UNEXPLAINED_SPEND_TOP_N",
    "verify_report.py:_VR_OPT64_MIN_RETRIED_RUNS",
    "verify_report.py:_VR_OPT108_SHORT_RUN_S",
    "verify_report.py:_VR_OPT108_MIN_PRICED_RUNS",
    "verify_report.py:_VR_OPT79_MIN_HITS",
    "verify_report.py:_VR_OPT79_MIN_MISSES",
    "verify_report.py:_VR_OPT79_MIN_WASTE_FRAC",
    "verify_report.py:_VR_OPT79_MIN_WASTE_S",
    "verify_report.py:_VR_OPT79_TAIL_MIN_FRAC",
    "verify_report.py:_VR_OPT79_POLE_MIN_HEADROOM_S",
    "verify_report.py:_VR_OPT80_MIN_SAMPLED_OCCURRENCES",
    "verify_report.py:_VR_OPT80_TAIL_P95_MULTIPLE",
    "verify_report.py:_VR_OPT80_TAIL_P95_ABS_S",
    "verify_report.py:_VR_OPT80_MIN_TAIL_RUNS",
    "verify_report.py:_VR_OPT80_MIN_PROVEN_TAIL_RUNS",
    "verify_report.py:_VR_OPT80_MIN_GAP_S",
    "verify_report.py:_VR_OPT80_LOG_PROBE_MAX",
    "verify_report.py:_VR_OPT81_MIN_SAMPLES_PER_LABEL",
    "verify_report.py:_VR_OPT81_DOWNSIZE_MIN_SAMPLES_PER_LABEL",
    "verify_report.py:_VR_OPT81_DOWNSIZE_MAX_ABS_DELTA_FRAC",
    "verify_report.py:_VR_OPT81_MIN_GAP_FRAC",
    "verify_report.py:_VR_OPT81_MIN_GAP_S",
    "verify_report.py:_VR_OPT81_COVERED_FRAC",
    "verify_report.py:_VR_OPT81_CACHE_LEVER_MIN_S",
    "verify_report.py:_VR_OPT83_MIN_SHARE",
    "verify_report.py:_VR_OPT83_MIN_STEP_S",
    "verify_report.py:_VR_OPT84_MIN_STEP_S",
    "verify_report.py:_VR_OPT84_MIN_SHARE",
    "verify_report.py:_VR_OPT84_INSTALL_MIN_SHARE",
    "verify_report.py:_VR_OPT84_TEST_MIN_SHARE",
    "verify_report.py:_VR_CACHE_TAIL_MIN_FRAC",
    "verify_report.py:_VR_CACHE_COLD_MISS_PCT",
    "verify_report.py:_VR_CACHE_FLOOR_BY_FIX_KEY",
    "verify_report.py:_VR_OPT57_NEAR_DEFAULT_TIMEOUT_S",
    "verify_report.py:_VR_OPT57_DEFAULT_KILL_CEILING_S",
    "verify_report.py:_VR_OPT57_MIN_TIMEOUT_S",
    "verify_report.py:_VR_OPT57_TIMEOUT_BUFFER_S",
    "verify_report.py:_VR_WITHHELD_JOBS_SHOWN",
    "verify_report.py:_VR_PARTIAL_MISS_FLOOR_PCT",
}

PROVISIONAL_MODULE_LANDING_MARKERS = {
    "gate_frequency_contract.py": "(#317)",
}

PROVISIONAL_SYMBOL_LANDING_MARKERS = {
    "gate_frequency_contract.py:POLE_HOLDS_UP_MIN_COUNT": "(#318)",
}

REQUIRED_PROVISIONAL_SOURCES = {
    "gate_frequency_contract.py:GATE_BOOKKEEPING_CUTOFF_S": 60.0,
    "gate_frequency_contract.py:GATE_MIN_COUNT_FOR_RANKING": 5,
    "gate_frequency_contract.py:GATE_INTERVAL_Z": 1.96,
    "gate_frequency_contract.py:POLE_HOLDS_UP_MIN_COUNT": 2,
}

REQUIRED_CURRENT_SOURCES = {
    "before_after.py:_ACCOUNT_WEEKLY_MIN_PAIRED_RUNS": 5,
    "blocking_path.py:_AGG_GATE_TRIVIAL_S": 30.0,
    "blocking_path.py:_DEFAULT_MINUTE_BUDGET_PERCENT": 5.0,
    "blocking_path.py:_ALSO_NOTICED_CAP": 12,
    "blocking_path.py:_CHAIN_MAKESPAN_DIVERGENCE_PCT": 25.0,
    "collect_runs.py:_OPT24_GO_PACKAGE_DOMINANT_SHARE": 0.6,
    "collect_runs.py:_OPT19_GO_MIN_INTERVALS": 2,
    "collect_runs.py:_OPT19_GO_MIN_JOB_SHARE": 0.2,
    "collect_runs.py:_OPT19_GO_MIN_TEST_SHARE": 0.5,
    "collect_runs.py:_OPT19_GO_RACE_HELPER_MIN_SPAWNS": 3,
    "blocking_path.py:_FLOOR_COOCCUR_MAJORITY_FRAC": 0.5,
    "blocking_path.py:_FLOOR_NEAR_UNIVERSAL_FRAC": 0.8,
    "blocking_path.py:_MAG_WIDE_REL": 0.25,
    "blocking_path.py:_OPT64_MIN_RETRIED_RUNS": 3,
    "blocking_path.py:_PARTIAL_MISS_FLOOR_PCT": 40.0,
    "blocking_path.py:_POLE_RECUR_FLOOR": 2,
    "blocking_path.py:_RARE_PRESENCE_FRAC": 0.5,
    "blocking_path.py:_RARE_PRESENCE_MIN_PR": 6,
    "blocking_path.py:_RUNNER_MINUTE_SPINE_CAP": 12,
    "blocking_path.py:_SEV_HIGH_S": 300.0,
    "blocking_path.py:_SEV_MED_S": 120.0,
    "blocking_path.py:_TIER2_CAP": 12,
    "blocking_path.py:_TOP_WORKFLOWS": 5,
    "blocking_path.py:_UNEXPLAINED_SPEND_TOP_N": 5,
    "blocking_path.py:_WALL_CLOCK_LONG_POLE_FLOOR_S": 30.0,
    "blocking_path.py:_WITHHELD_JOBS_SHOWN": 5,
    "collect_runs.py:_AGG_GATE_TRIVIAL_S": 30.0,
    "collect_runs.py:_CACHE_BUDGET_FULL_FRACTION": 0.9,
    "collect_runs.py:_CACHE_COLD_MISS_PCT": 99.5,
    "collect_runs.py:_CACHE_TAIL_MIN_FRAC": 0.25,
    "collect_runs.py:_COST_RUNLIST_MAX": 100,
    "collect_runs.py:_DEEPEN_TOP_CHECKS": 12,
    "collect_runs.py:_DEFAULT_BRANCH_PUSH_SAMPLE_MAX": 10,
    "collect_runs.py:_OPT107_BATCH_WINDOW_S": 3600,
    "collect_runs.py:_OPT107_MIN_BATCHABLE_RUNS": 2,
    "collect_runs.py:_OPT107_MIN_BATCHABLE_SHARE": 0.25,
    "collect_runs.py:_DEPENDENCY_CACHE_FLOOR_PCT": 50.0,
    "collect_runs.py:_GHA_DEFAULT_JOB_TIMEOUT_S": 21600.0,
    "collect_runs.py:_MAG_WIDE_REL": 0.25,
    "collect_runs.py:_MIN_TIMED_RUNS": 3,
    "collect_runs.py:_NOOP_FLOOR_S": 30.0,
    "collect_runs.py:_OPT25_UNIVERSAL_HOUSEKEEPING_MAX_S": 60.0,
    "collect_runs.py:_OPT57_DEFAULT_KILL_CEILING_S": 22500.0,
    "collect_runs.py:_OPT57_KILL_GRACE_S": 900.0,
    "collect_runs.py:_OPT57_MIN_TIMEOUT_S": 900.0,
    "collect_runs.py:_OPT57_NEAR_DEFAULT_TIMEOUT_S": 20520.0,
    "collect_runs.py:_OPT57_TIMEOUT_BUFFER_S": 600.0,
    "collect_runs.py:_OPT57_TIMEOUT_MULTIPLIER": 1.5,
    "collect_runs.py:_OPT64_MIN_RETRIED_RUNS": 3,
    "collect_runs.py:_OPT108_SHORT_RUN_S": 30.0,
    "collect_runs.py:_OPT108_MIN_PRICED_RUNS": 3,
    "collect_runs.py:_OPT79_MIN_HITS": 3,
    "collect_runs.py:_OPT79_MIN_MISSES": 3,
    "collect_runs.py:_OPT79_MIN_WASTE_FRAC": 0.2,
    "collect_runs.py:_OPT79_MIN_WASTE_S": 5.0,
    "collect_runs.py:_OPT79_POLE_MIN_HEADROOM_S": 1.0,
    "collect_runs.py:_OPT80_LOG_PROBE_MAX": 4,
    "collect_runs.py:_OPT80_MIN_GAP_S": 20.0,
    "collect_runs.py:_OPT80_MIN_PROVEN_TAIL_RUNS": 2,
    "collect_runs.py:_OPT80_MIN_SAMPLED_OCCURRENCES": 6,
    "collect_runs.py:_OPT80_MIN_TAIL_RUNS": 2,
    "collect_runs.py:_OPT80_TAIL_P95_ABS_S": 30.0,
    "collect_runs.py:_OPT80_TAIL_P95_MULTIPLE": 3.0,
    "collect_runs.py:_OPT81_CACHE_LEVER_MIN_S": 30.0,
    "collect_runs.py:_OPT81_COVERED_FRAC": 0.5,
    "collect_runs.py:_OPT81_MIN_GAP_FRAC": 0.25,
    "collect_runs.py:_OPT81_MIN_GAP_S": 30.0,
    "collect_runs.py:_OPT81_MIN_SAMPLES_PER_LABEL": 8,
    "collect_runs.py:_OPT81_DOWNSIZE_MIN_SAMPLES_PER_LABEL": 5,
    "collect_runs.py:_OPT81_DOWNSIZE_MAX_ABS_DELTA_FRAC": 0.05,
    "collect_runs.py:_OPT82_MIN_LINT_P50_S": 60.0,
    "collect_runs.py:_OPT83_MIN_SHARE": 0.15,
    "collect_runs.py:_OPT83_MIN_STEP_S": 20.0,
    "collect_runs.py:_OPT84_MIN_SHARE": 0.0,
    "collect_runs.py:_OPT84_MIN_STEP_S": 20.0,
    "collect_runs.py:_OPT84_INSTALL_MIN_SHARE": 0.15,
    "collect_runs.py:_OPT84_TEST_MIN_SHARE": 0.15,
    "collect_runs.py:_OPT105_MIN_DUPLICATE_STEP_S": 20.0,
    "collect_runs.py:_OPT105_MIN_JOB_SHARE": 0.15,
    "collect_runs.py:_OPT106_MIN_JOB_SHARE": 0.2,
    "collect_runs.py:_OPT106_MIN_PROFILE_S": 30.0,
    "blocking_path.py:_OPT106_MIN_JOB_SHARE": 0.2,
    "blocking_path.py:_OPT106_MIN_PROFILE_S": 30.0,
    "collect_runs.py:_OPT98_CHURN_SAMPLE": 30,
    "collect_runs.py:_OPT98_DIFFERENT_RATIO": 1.5,
    "collect_runs.py:_OPT98_MIN_MERGES_PER_DAY": 30,
    "collect_runs.py:_OPT98_MIN_RUNS": 15,
    "collect_runs.py:_OPT98_REPROVE_RATIO": 0.8,
    "collect_runs.py:_OPT98_WINDOW_DAYS": 30,
    "collect_runs.py:_POLE_RECUR_FLOOR": 2,
    "collect_runs.py:_PUSH_LANE_RARE_PER_30D": 8,
    "collect_runs.py:_RARE_PRESENCE_FRAC": 0.5,
    "collect_runs.py:_RARE_PRESENCE_MIN_PR": 6,
    "collect_runs.py:_SHALLOW_RUNS": 10,
    "collect_runs.py:_SUCCESS_ONLY_CAVEAT_FAILURE_RATE": 0.2,
    "collect_runs.py:_SUCCESS_ONLY_CAVEAT_MIN_RUNS": 10,
    "collect_runs.py:_TRIAGE_RECOVER_GATE_FRAC": 0.5,
    "collect_runs.py:_TRIAGE_WALLCLOCK_FLOOR_S": 90.0,
    "pr_lifecycle.py:MIN_MEASURED": 10,
    "pr_sample_contract.py:PR_SAMPLE_CANDIDATE_PAGE_CAP": 12,
    "pr_sample_contract.py:PR_SAMPLE_JOB_LIST_READ_CAP": 1200,
    "pr_sample_contract.py:PR_SAMPLE_MIN_DISTINCT_DAYS": 5,
    "pr_sample_contract.py:PR_SAMPLE_PARTIAL_MAJORITY_DENOMINATOR": 2,
    "pr_sample_contract.py:PR_SAMPLE_PARTIAL_MAJORITY_NUMERATOR": 1,
    "pr_sample_contract.py:PR_SAMPLE_TARGET": 100,
    "verify_report.py:_CEILING_MIN_GATING_PR": 5,
    "verify_report.py:_VR_DEFAULT_MINUTE_BUDGET_PERCENT": 5.0,
    "verify_report.py:_VR_AGG_GATE_TRIVIAL_S": 30.0,
    "verify_report.py:_VR_CACHE_COLD_MISS_PCT": 99.5,
    "verify_report.py:_VR_CACHE_FLOOR_BY_FIX_KEY": {
        "dependency-cache": 50.0
    },
    "verify_report.py:_VR_CACHE_TAIL_MIN_FRAC": 0.25,
    "verify_report.py:_VR_CHAIN_DIVERGENCE_PCT": 25.0,
    "verify_report.py:_VR_DEFAULT_BRANCH_PUSH_SAMPLE_MAX": 10,
    "verify_report.py:_VR_OPT57_DEFAULT_KILL_CEILING_S": 22500.0,
    "verify_report.py:_VR_OPT57_DEFAULT_TIMEOUT_MIN": 360.0,
    "verify_report.py:_VR_OPT57_MIN_SUCCESS_SAMPLES": 3,
    "verify_report.py:_VR_OPT57_MIN_TIMEOUT_S": 900.0,
    "verify_report.py:_VR_OPT57_NEAR_DEFAULT_TIMEOUT_S": 20520.0,
    "verify_report.py:_VR_OPT57_TIMEOUT_BUFFER_S": 600.0,
    "verify_report.py:_VR_OPT57_TIMEOUT_MULTIPLIER": 1.5,
    "verify_report.py:_VR_OPT64_MIN_RETRIED_RUNS": 3,
    "verify_report.py:_VR_OPT108_SHORT_RUN_S": 30.0,
    "verify_report.py:_VR_OPT108_MIN_PRICED_RUNS": 3,
    "verify_report.py:_VR_OPT79_MIN_HITS": 3,
    "verify_report.py:_VR_OPT79_MIN_MISSES": 3,
    "verify_report.py:_VR_OPT79_MIN_WASTE_FRAC": 0.2,
    "verify_report.py:_VR_OPT79_MIN_WASTE_S": 5.0,
    "verify_report.py:_VR_OPT79_POLE_MIN_HEADROOM_S": 1.0,
    "verify_report.py:_VR_OPT79_TAIL_MIN_FRAC": 0.25,
    "verify_report.py:_VR_OPT80_LOG_PROBE_MAX": 4,
    "verify_report.py:_VR_OPT80_MIN_GAP_S": 20.0,
    "verify_report.py:_VR_OPT80_MIN_PROVEN_TAIL_RUNS": 2,
    "verify_report.py:_VR_OPT80_MIN_SAMPLED_OCCURRENCES": 6,
    "verify_report.py:_VR_OPT80_MIN_TAIL_RUNS": 2,
    "verify_report.py:_VR_OPT80_TAIL_P95_ABS_S": 30.0,
    "verify_report.py:_VR_OPT80_TAIL_P95_MULTIPLE": 3.0,
    "verify_report.py:_VR_OPT81_CACHE_LEVER_MIN_S": 30.0,
    "verify_report.py:_VR_OPT81_COVERED_FRAC": 0.5,
    "verify_report.py:_VR_OPT81_MIN_GAP_FRAC": 0.25,
    "verify_report.py:_VR_OPT81_MIN_GAP_S": 30.0,
    "verify_report.py:_VR_OPT81_MIN_SAMPLES_PER_LABEL": 8,
    "verify_report.py:_VR_OPT81_DOWNSIZE_MIN_SAMPLES_PER_LABEL": 5,
    "verify_report.py:_VR_OPT81_DOWNSIZE_MAX_ABS_DELTA_FRAC": 0.05,
    "verify_report.py:_VR_OPT83_MIN_SHARE": 0.15,
    "verify_report.py:_VR_OPT83_MIN_STEP_S": 20.0,
    "verify_report.py:_VR_OPT84_MIN_SHARE": 0.0,
    "verify_report.py:_VR_OPT84_MIN_STEP_S": 20.0,
    "verify_report.py:_VR_OPT84_INSTALL_MIN_SHARE": 0.15,
    "verify_report.py:_VR_OPT84_TEST_MIN_SHARE": 0.15,
    "verify_report.py:_VR_OPT106_MIN_JOB_SHARE": 0.2,
    "verify_report.py:_VR_OPT106_MIN_PROFILE_S": 30.0,
    "verify_report.py:_VR_OPT106_MIN_STEP_SHARE": 0.15,
    "verify_report.py:_VR_OPT106_MIN_STEP_S": 20.0,
    "verify_report.py:_VR_PARTIAL_MISS_FLOOR_PCT": 40.0,
    "verify_report.py:_VR_POLE_HOLDS_UP_MIN_COUNT": 2,
    "verify_report.py:_VR_POLE_RECUR_FLOOR": 2,
    "verify_report.py:_VR_RARE_PRESENCE_FRAC": 0.5,
    "verify_report.py:_VR_RARE_PRESENCE_MIN_PR": 6,
    "verify_report.py:_VR_RUNNER_MINUTE_SPINE_CAP": 12,
    "verify_report.py:_VR_TIER2_CAP": 12,
    "verify_report.py:_VR_UNEXPLAINED_SPEND_TOP_N": 5,
    "verify_report.py:_VR_WITHHELD_JOBS_SHOWN": 5,
    "verify_report.py:_WALL_CLOCK_LONG_POLE_FLOOR_S": 30.0
}


# Compatibility inventory from before automatic discovery. New constants are
# checked from the engine source and must never be added here.
# Each still-unreviewed entry inherits the written reason for its group.
_LEGACY_EXEMPTIONS_BY_REASON = {
    "Historical before-and-after log-read limits bound retained comparison evidence.": """
        before_after.py:_VERIFY_LOG_JOB_CAP
        before_after.py:_VERIFY_LOG_TOTAL_CHAR_CAP
    """,
    "Existing waterfall and table layout constants preserve report structure.": """
        blocking_path.py:_BARW
        blocking_path.py:_CORELEN
        blocking_path.py:_DURW
        blocking_path.py:_LBLW
        blocking_path.py:_MARKCOL
        blocking_path.py:_PCTW
        blocking_path.py:_SEVERITY_ORDER
        blocking_path.py:_TIER2_SHORT_TITLE_MAX
    """,
    "Existing log-pattern thresholds await a separate detector review.": """
        blocking_path.py:_ANDROID_CONNECTED_WALL_FLOOR_S
        blocking_path.py:_ANDROID_MIN_MODULES
        blocking_path.py:_BENCH_RERUNS_FLOOR
        blocking_path.py:_BUILDX_COLD_WALL_FLOOR_S
        blocking_path.py:_BUILDX_MIN_WORK_STEPS
        blocking_path.py:_CARGO_MIN_BINARIES
        blocking_path.py:_CARGO_SERIAL_WALL_FLOOR_S
        blocking_path.py:_GRADLE_TEST_WALL_FLOOR_S
        blocking_path.py:_LHCI_AUDITS_FLOOR
        blocking_path.py:_LHCI_MIN_AUDITS_PER_URL
        blocking_path.py:_LIFECYCLE_BUILD_FLOOR_S
        blocking_path.py:_OPT97_ROW_ENTRIES
        blocking_path.py:_PYTEST_MIN_ITEMS
        blocking_path.py:_PYTEST_SERIAL_WALL_FLOOR_S
        blocking_path.py:_RECONCILE_TOL_S
    """,
    "Current collection limits bound requests, retries and memory use.": """
        collect_runs.py:_FETCH_CONCURRENCY_DEFAULT
        collect_runs.py:_FETCH_CONCURRENCY_MAX
        collect_runs.py:_GH_JITTER_S
        collect_runs.py:_GH_MAX_ATTEMPTS
        collect_runs.py:_GH_MAX_BACKOFF_S
        collect_runs.py:_GH_MAX_GIVEUPS
        collect_runs.py:_GH_MAX_PAGES
        collect_runs.py:_GH_RATE_LIMIT_FLOOR_S
        collect_runs.py:_GH_TOTAL_BACKOFF_BUDGET_S
        collect_runs.py:_GH_TRANSIENT_BASE_S
        collect_runs.py:_JOBS_PAGE_SIZE
        collect_runs.py:_REST_BURST
        collect_runs.py:_REST_RATE_PER_MIN
        pr_lifecycle.py:PAGE_SIZE
        request_estimate.py:COLLECT_MAX_RUNS
        request_estimate.py:LIFECYCLE_GRAPHQL_PAGES
        request_estimate.py:RULESET_DETAIL_ALLOWANCE
        request_estimate.py:_CACHE_EVIDENCE_CAP
        request_estimate.py:_MAGNITUDE_SAMPLE_MAX
        run.py:_STEP_TIMEOUT_S
    """,
    "Existing probe and sample ceilings bound API load and partial evidence.": """
        collect_runs.py:_CACHE_PUSH_PROBE_MAX
        collect_runs.py:_COST_DEEPEN_TOP_WORKFLOWS
        collect_runs.py:_DRILL_DISTINCT_MATRICES
        collect_runs.py:_GO_PARALLEL_MAX_FILES
        collect_runs.py:_GO_PARALLEL_MAX_FILE_BYTES
        collect_runs.py:_OPT105_YAML_MAX_DEPTH
        collect_runs.py:_OPT105_YAML_MAX_NODES
        collect_runs.py:_OPT106_MAX_EXPANSIONS
        collect_runs.py:_OPT112_MAX_FRESH_LOGS
        collect_runs.py:_OPT112_MAX_OLD_LOGS
        collect_runs.py:_OPT19_GO_MAX_FILES
        collect_runs.py:_OPT19_GO_MAX_FILE_BYTES
        collect_runs.py:_OPT32_CHANGED_FILES_MAX_PAGES
        collect_runs.py:_OPT43_CANCELLED_RUN_PROBE_MAX
        collect_runs.py:_OPT79_LOG_PROBE_MAX
        collect_runs.py:_OPT79_MAX_CANDIDATE_JOBS
        collect_runs.py:_OPT79_REPO_LOG_BUDGET
        collect_runs.py:_OPT82_MAX_SCRIPT_DEPTH
        collect_runs.py:_OPT84_MAX_LEAF_EXPANSIONS
        collect_runs.py:_OPT84_MAX_UNWRAP
        collect_runs.py:_OPT97_DENSE_JOB_RUNS
        collect_runs.py:_OPT97_DENSE_RUN_PAGES
        collect_runs.py:_STEP_START_SENTINEL_MAX_YEAR
        collect_runs.py:_TIMING_SPREAD_MAX_SAMPLE_IDS
    """,
    "Established detector thresholds or sizing tables await a separate calibration review.": """
        collect_runs.py:_BILL_GAP_TOP_JOBS
        collect_runs.py:_BILL_GAP_TOP_WORKFLOWS
        collect_runs.py:_CACHE_LIMIT_UNKNOWN_ABOVE
        collect_runs.py:_COLLISION_WORKFLOWS_NAMED
        collect_runs.py:_CONSOLIDATION_MIN_JOBS
        collect_runs.py:_CONSOLIDATION_MIN_SETUP_P50_S
        collect_runs.py:_CONSOLIDATION_MIN_SETUP_SHARE
        collect_runs.py:_CURRENT_VERSION_ANCHOR_RUNS
        collect_runs.py:_GO_PARALLEL_MIN_TEST_S
        collect_runs.py:_LEGACY_SIZING
        collect_runs.py:_OPT112_FRESH_ARCHIVE_DAYS
        collect_runs.py:_OPT112_MIN_RUNS_PER_WINDOW
        collect_runs.py:_OPT112_MIN_SLOWDOWN_S
        collect_runs.py:_OPT112_TRIM_CUTOFF_DAYS
        collect_runs.py:_OPT19_GO_UNITS
        collect_runs.py:_OPT79_BUILDKIT_EXPORT_FLOOR_S
        collect_runs.py:_OPT79_BUILDKIT_MIN_RUNS
        collect_runs.py:_OPT79_SETUP_CACHE_INPUTS
        collect_runs.py:_OPT79_SETUP_NODE_AUTO_CACHE_FROM_MAJOR
        collect_runs.py:_OPT80_MAX_UNTIMESTAMPED_FRACTION
        collect_runs.py:_OPT82_ESLINT_PER_FILE_LOOKUP_MAJOR
        collect_runs.py:_OPT84_TABLE
        collect_runs.py:_ROUNDING_MIN_MATRIX_LEGS
        collect_runs.py:_ROUNDING_TINY_JOB_MAX_S
        collect_runs.py:_STEP_JOB_START_SLACK_S
        collect_runs.py:_STRUCTURAL_TOP_N
        collect_runs.py:_STRUCT_TEST_SCOPE_FRACTION
        collect_runs.py:_STRUCT_WARM_FLOOR_S
        joint_scenario.py:CONCURRENCY_TOLERANCE_S
        joint_scenario.py:DISPLAY_DECIMALS
        summary.py:_ACTIVE_30D_RUNS
    """,
    "Existing schema values keep readers compatible with published reports.": """
        blocking_path.py:_SHARD_FLOOR_VERSION
        blocking_path.py:_TIMING_SPREAD_VERSION
        collect_runs.py:_SHARD_FLOOR_VERSION
        collect_runs.py:_TIMING_SPREAD_VERSION
        joint_scenario.py:SCENARIO_CONTRACT_VERSION
    """,
    "Existing reader bounds limit discovery depth, inputs or parser work.": """
        scan.py:_IF_DNF_CAP
        scan.py:_MAX_LOCAL_ACTION_DEPTH
        scan.py:_MAX_STATUS_SOURCES
        scan.py:_OPT113_FILE_CAP
        scan.py:_OPT113_MAX_BYTES
        scan.py:_OPT19_FILE_CAP
        scan.py:_OPT28_JUSTIFY_LOOKBACK
        scan.py:_OPT32_PATH_SCAN_DIR_CAP
        scan.py:_OPT32_SOURCE_BYTES
        scan.py:_OPT32_SOURCE_READ_CAP
        scan.py:_OPT91_REPO_FILE_BYTES
        scan.py:_OPT91_REPO_FILE_CAP
        scan.py:_SCRIPT_MAX_BYTES
        scan.py:_STATUS_SOURCE_MAX_CHARS
        scan.py:_TAL_MAX_FOLLOW
        scan.py:_VITEST_CONFIG_MAX_DEPTH
        scan.py:_VITEST_CONFIG_MAX_FILES
        scan.py:_VITEST_CONFIG_MAX_FOLLOW
        tsconfig.py:_MAX_CONFIG_BYTES
        tsconfig.py:_MAX_CONFIG_FILES
        untrusted_wrap.py:_ISSUED_BLOCKS_MAX
        untrusted_wrap.py:_MAX_PASSES
        workflow_steps.py:WALK_MAX_DEPTH
        workflow_steps.py:WALK_MAX_NODES
    """,
    "Existing verifier tolerances or display allowances are calibrated to recorded fixtures.": """
        verify_report.py:_CEILING_ABS_TOL_S
        verify_report.py:_CEILING_REL_TOL
        verify_report.py:_RECOVERABLE_WAIT_TOL_S
        verify_report.py:_VR_JOB_RUN_MAX_S
        verify_report.py:_VR_OPT84_TS_NATIVE_MAJOR
        verify_report.py:_VR_POLE_LABEL_WIDTH
        verify_report.py:_VR_PUSH_LABEL_WIDTH
        verify_report.py:_VR_STEP_ROUNDING_S
    """,
}
LEGACY_UNDOCUMENTED_CONSTANTS = {
    source: reason
    for reason, sources in _LEGACY_EXEMPTIONS_BY_REASON.items()
    for source in sources.split()
}

@functools.cache
def _syntax_tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


@functools.cache
def _assignment_nodes(path: Path) -> dict[str, ast.expr]:
    out: dict[str, ast.expr] = {}
    for node in ast.walk(_syntax_tree(path)):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, ast.Name) and node.value is not None:
                out[target.id] = node.value
    return out


_BINARY_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.LShift: operator.lshift,
}


@functools.cache
def _assignments(path: Path) -> dict[str, object]:
    nodes = _assignment_nodes(path)
    values: dict[str, object] = {}

    def evaluate(node: ast.expr, stack: frozenset[str]) -> object:
        try:
            return ast.literal_eval(node)
        except (ValueError, TypeError):
            pass
        if path.name == "collect_runs.py" and isinstance(node, ast.Call) and not node.args:
            # Evaluate the log window at the default worker width without
            # importing the collector or reading an operator's env override.
            if ("_FETCH_CONCURRENCY" in stack and "_FETCH_CONCURRENCY_DEFAULT" in nodes
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "_resolve_fetch_concurrency" and not node.keywords):
                return evaluate(nodes["_FETCH_CONCURRENCY_DEFAULT"],
                                stack | {"_FETCH_CONCURRENCY_DEFAULT"})
            # Express this one duration in seconds in the contract.
            if ("_OPT97_DENSE_LOOKBACK" in stack
                    and isinstance(node.func, ast.Attribute) and node.func.attr == "timedelta"
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "_dt"
                    and len(node.keywords) == 1 and node.keywords[0].arg == "hours"):
                return 3600 * evaluate(node.keywords[0].value, stack)
        if isinstance(node, ast.Name):
            if node.id in stack or node.id not in nodes:
                raise ValueError(node.id)
            if node.id not in values:
                values[node.id] = evaluate(nodes[node.id], stack | {node.id})
            return values[node.id]
        if isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPS:
            return _BINARY_OPS[type(node.op)](
                evaluate(node.left, stack), evaluate(node.right, stack))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = evaluate(node.operand, stack)
            return value if isinstance(node.op, ast.UAdd) else -value
        raise ValueError(ast.dump(node))

    for name, node in nodes.items():
        try:
            values[name] = evaluate(node, frozenset({name}))
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    return values


@functools.cache
def _symbols(path: Path) -> set[str]:
    return {
        node.name for node in ast.walk(_syntax_tree(path))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    } | set(_assignment_nodes(path))


def _module(source: str) -> tuple[Path, str]:
    module, symbol = source.split(":", 1)
    if module == "verify_report.py":
        return SKILL / "tests" / module, symbol
    return SCRIPTS / module, symbol


def _assert_value(source: str, expected: object) -> None:
    path, symbol = _module(source)
    assert path.exists(), f"missing contract module {path.name}"
    assignments = _assignments(path)
    assert symbol in assignments, f"unknown source {source}"
    assert assignments[symbol] == expected, (
        f"{source}: documented {expected!r}, engine has {assignments[symbol]!r}")


def _contract(text: str) -> dict[str, dict[str, object]]:
    match = _CONTRACT_FENCE.search(text)
    assert match, "report-defaults.md must carry the machine-readable contract"
    rows = json.loads(match.group(1))
    for row in rows.values():
        sources = row.get("sources", {})
        for source, value in sources.items():
            # The docs state storage defaults in GiB. Their engine constants
            # are in bytes, so compare after an exact binary-unit conversion.
            if source.endswith("_BYTES") and isinstance(value, dict) and set(value) == {"GiB"}:
                assert type(value["GiB"]) is int and value["GiB"] > 0, source
                sources[source] = value["GiB"] * 1024 ** 3
    return rows


def _pattern_contract_rows():
    for path in sorted(PATTERN_DOCS.glob("opt*.md")):
        text = path.read_text(encoding="utf-8")
        if _CONTRACT_FENCE.search(text):
            for key, row in _contract(text).items():
                yield f"{path.name}:{key}", row


def _contains_number(value: object) -> bool:
    if type(value) in (int, float):
        return True
    if isinstance(value, dict):
        return any(map(_contains_number, value.values()))
    if isinstance(value, (tuple, list, set)):
        return any(map(_contains_number, value))
    return False


def _has_numeric_literal(node: ast.AST | None) -> bool:
    return node is not None and any(
        isinstance(child, ast.Constant) and type(child.value) in (int, float)
        for child in ast.walk(node))


def _new_engine_defaults() -> dict[str, object]:
    """New module-level numeric constants require a default or a local exemption.

    A constant is a report-default candidate when it is a module-level
    upper-case name whose value is numeric or whose expression contains a
    numeric literal, a named constant in a detector module, or one marked
    `# report-defaults: tracked`. A candidate the contract cannot read
    (a call, a conditional, a tuple unpack, a number inline in a PATTERN
    record) fails closed rather than passing unclassified.
    """
    expected = {}
    verifier = SKILL / "tests" / "verify_report.py"
    for path in [*sorted(SCRIPTS.rglob("*.py")), verifier]:
        module = path.relative_to(SCRIPTS).as_posix() if path != verifier else path.name
        lines = path.read_text(encoding="utf-8").splitlines()
        values = _assignments(path)
        for node in _syntax_tree(path).body:
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            comment = lines[node.end_lineno - 1].partition("#")[2].strip()
            if comment == "report-defaults: internal":
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, (ast.Tuple, ast.List)):
                    names = [f"{module}:{name.id}" for name in ast.walk(target)
                             if isinstance(name, ast.Name) and name.id.isupper()]
                    assert not names or not _has_numeric_literal(node.value), (
                        f"cannot read report default {names[0]}: assign each "
                        "constant on its own line")
                    continue
                if not isinstance(target, ast.Name) or not target.id.isupper():
                    continue
                source = f"{module}:{target.id}"
                if source in REQUIRED_CURRENT_SOURCES or source in REQUIRED_PROVISIONAL_SOURCES:
                    continue
                if module.startswith("detectors/opt") and target.id == "PATTERN":
                    assert not _has_numeric_literal(node.value), (
                        f"cannot read report default {source}: move the number "
                        "into a named module constant and document it")
                    continue
                if comment == "report-defaults: tracked" or module.startswith("detectors/opt") or (
                        source not in LEGACY_UNDOCUMENTED_CONSTANTS
                        and (_contains_number(values.get(target.id))
                             or _has_numeric_literal(node.value))):
                    assert target.id in values, (
                        f"cannot read report default {source}: write it as a literal "
                        "expression, or mark it `# report-defaults: internal`")
                    expected[source] = values[target.id]
    return expected


def test_report_defaults_review_covers_every_owner_decision():
    assert DOC.exists(), "report-defaults.md is missing"
    text = DOC.read_text(encoding="utf-8")
    assert "Status: **awaiting owner approval**" in text
    decisions = set(re.findall(r"^### `([^`]+)`$", text, re.MULTILINE))
    assert decisions == REQUIRED_DECISIONS, REQUIRED_DECISIONS ^ decisions
    for decision in decisions:
        section = text.split(f"### `{decision}`", 1)[1].split("\n### ", 1)[0]
        for field in ("**Current value:**", "**Report statements:**", "**Reason:**",
                      "**Proposed decision:**"):
            assert field in section, f"{decision} lacks {field}"
        if decision in APPROVED_DECISIONS:
            assert APPROVED_DECISIONS[decision] in section, (
                f"{decision} lacks its recorded owner approval")
            assert "awaiting owner approval" not in section, (
                f"{decision} is approved but still reads as pending")
        else:
            assert "awaiting owner approval" in section, (
                f"{decision} does not preserve its pending approval status")
    assert set(APPROVED_DECISIONS) <= REQUIRED_DECISIONS
    assert "references/report-defaults.md" in (SKILL / "SKILL.md").read_text(encoding="utf-8")


def test_report_defaults_machine_contract_matches_the_engine():
    text = DOC.read_text(encoding="utf-8")
    contract = _contract(text)
    assert contract, "the report-defaults contract cannot be empty"
    assert {row.get("decision") for row in contract.values()} == REQUIRED_DECISIONS
    rows = [*contract.items(), *_pattern_contract_rows()]
    planned_sources = {
        source: value
        for row in contract.values()
        for source, value in row.get("planned_sources", {}).items()
    }
    documented_sources = {}
    for key, row in rows:
        assert row.get("decision") in REQUIRED_DECISIONS, key
        for source, value in row.get("sources", {}).items():
            assert documented_sources.setdefault(source, value) == value, (
                f"conflicting documentation for report default {source}")
    # A landing is recorded either in CHANGELOG.md or, until the next assembly,
    # in a pending fragment under changelog.d/.
    changelog = "\n".join(
        p.read_text(encoding="utf-8")
        for p in [SKILL / "CHANGELOG.md", *sorted((SKILL / "changelog.d").glob("*.md"))]
        if p.name != "README.md")
    assert REQUIRED_VERIFIER_MIRRORS <= documented_sources.keys()
    expected = REQUIRED_CURRENT_SOURCES | _new_engine_defaults()
    assert documented_sources == expected, (
        f"missing report defaults: {sorted(expected.keys() - documented_sources.keys())}; "
        f"unexpected report defaults: {sorted(documented_sources.keys() - expected.keys())}; "
        f"changed report defaults: {sorted(source for source in expected.keys() & documented_sources.keys()
                                            if expected[source] != documented_sources[source])}"
    )
    assert REQUIRED_PROVISIONAL_SOURCES.items() <= planned_sources.items()
    for key, row in rows:
        for source, expected in row.get("sources", {}).items():
            _assert_value(source, expected)
        for source in row.get("symbols", []):
            path, symbol = _module(source)
            assert path.exists() and symbol in _symbols(path), f"{key}: unknown source {source}"
        # #317/#318 own these provisional modules. Pin the proposed values
        # now; once a module is present on this branch, the same guard checks it.
        for source, expected in row.get("planned_sources", {}).items():
            path, symbol = _module(source)
            if not path.exists():
                marker = PROVISIONAL_MODULE_LANDING_MARKERS[path.name]
                assert marker not in changelog, (
                    f"missing landed provisional module {path.name} ({marker})")
                continue
            names = _assignment_nodes(path)
            if path.name == "gate_frequency_contract.py" and symbol == "POLE_HOLDS_UP_MIN_COUNT":
                # #317 creates the shared module; #318 adds this fourth value.
                if symbol not in names:
                    marker = PROVISIONAL_SYMBOL_LANDING_MARKERS[source]
                    assert marker not in changelog, (
                        f"missing landed provisional source {source} ({marker})")
                    continue
            assert symbol in names, f"missing provisional source {source}"
            _assert_value(source, expected)

    collect_source = (SCRIPTS / "collect_runs.py").read_text(encoding="utf-8")
    assert "end - _dt.timedelta(days=30)" in collect_source
    assert "**Current value:** a minimum target of 100 completed PR commits" in text
    assert "when history permits" in text
    assert re.search(r"does\s+not set this population", text)
    assert "**Current value:** 30 days" in text
    assert "collect_runs.py::_window_30d" in text

    tree = ast.parse(collect_source)
    split = next(node for node in tree.body
                 if isinstance(node, ast.FunctionDef) and node.name == "_bimodal_split")
    defaults = {
        arg.arg: ast.literal_eval(default)
        for arg, default in zip(split.args.kwonlyargs, split.args.kw_defaults)
    }
    assert defaults == {"min_n": 8, "min_frac": 0.30,
                        "min_ratio": 1.6, "min_high_s": 60.0}
    assert "**Keep 8 / 30% / 1.6x / 60 seconds.**" in text
    assert "when per-pole co-occurrence data is available" in text
    assert "presence fallback" in text
    assert "`max(3 × P50, P50 + 30 seconds)`" in text
    assert "`max(15 minutes, P99 + 10 minutes, 1.5 × P99)`" in text
    assert "`_TRIAGE_RECOVER_GATE_FRAC = 0.5`" in text

    for pattern in ("OPT29", "OPT35", "OPT38", "OPT44"):
        assert re.search(
            rf'"{pattern}"\s*:\s*\{{[^}}]*"hit_rate"\s*:\s*0\.1(?:0)?\b',
            collect_source, re.DOTALL), pattern
    assert "10% modeled occurrence for OPT29, OPT35, OPT38, and OPT44" in text


def test_every_shared_pr_sample_constant_is_reviewed():
    """A value added to the shared PR-sample contract must be reviewed here
    too, or the owner approves a contract that silently grew (#333 added the
    job-list read cap this way)."""
    path = SCRIPTS / "pr_sample_contract.py"
    shared = {f"pr_sample_contract.py:{name}" for name in _assignments(path)
              if name.isupper()}
    documented = {
        source
        for row in _contract(DOC.read_text(encoding="utf-8")).values()
        for source in row.get("sources", {})
    }
    assert shared <= documented, sorted(shared - documented)


def test_undocumented_report_cap_fails_the_contract(tmp_path, monkeypatch):
    scripts = tmp_path / "scripts"
    shutil.copytree(SCRIPTS, scripts, ignore=shutil.ignore_patterns("__pycache__"))
    renderer = scripts / "blocking_path.py"
    before = renderer.read_text(encoding="utf-8")
    after = before.replace(
        "_UNEXPLAINED_SPEND_TOP_N = 5",
        "_UNEXPLAINED_SPEND_TOP_N = 5\n_UNEXPLAINED_SPEND_DISPLAY_CAP = 4",
        1,
    ).replace(
        "[:_UNEXPLAINED_SPEND_TOP_N]",
        "[:min(_UNEXPLAINED_SPEND_TOP_N, _UNEXPLAINED_SPEND_DISPLAY_CAP)]",
        1,
    )
    assert after.count("_UNEXPLAINED_SPEND_DISPLAY_CAP") == 2
    renderer.write_text(after, encoding="utf-8")
    monkeypatch.setitem(globals(), "SCRIPTS", scripts)

    with pytest.raises(AssertionError, match="blocking_path.py:_UNEXPLAINED_SPEND_DISPLAY_CAP"):
        test_report_defaults_machine_contract_matches_the_engine()

    # Keep the real pattern-local rows; only the new row is added beside them.
    pattern_docs = tmp_path / "patterns"
    shutil.copytree(PATTERN_DOCS, pattern_docs)
    source = "blocking_path.py:_UNEXPLAINED_SPEND_DISPLAY_CAP"
    row = {"display-cap": {"decision": "rendered-row-caps", "sources": {source: 4}}}
    (pattern_docs / "opt900-spend.md").write_text(
        f"```json report-defaults-contract\n{json.dumps(row)}\n```\n", encoding="utf-8")
    monkeypatch.setitem(globals(), "PATTERN_DOCS", pattern_docs)
    test_report_defaults_machine_contract_matches_the_engine()


def _mutated_scripts(tmp_path, monkeypatch, relative: str, anchor: str, inserted: str):
    scripts = tmp_path / "scripts"
    shutil.copytree(SCRIPTS, scripts, ignore=shutil.ignore_patterns("__pycache__"))
    target = scripts / relative
    before = target.read_text(encoding="utf-8")
    assert before.count(anchor) == 1, anchor
    target.write_text(before.replace(anchor, inserted + anchor, 1), encoding="utf-8")
    monkeypatch.setitem(globals(), "SCRIPTS", scripts)


@pytest.mark.parametrize(("relative", "anchor", "inserted", "message"), [
    # Shapes a value-only classifier skips because the evaluator cannot read
    # them: each must fail closed instead of passing silently.
    ("collect_runs.py", "\n_BILL_GAP_TOP_JOBS = ", "\n_NEW_LOG_BYTES_CAP = 2 ** 20",
     "collect_runs.py:_NEW_LOG_BYTES_CAP"),
    ("collect_runs.py", "\n_BILL_GAP_TOP_JOBS = ",
     "\n_NEW_REPORT_WINDOW = _dt.timedelta(days=14)", "collect_runs.py:_NEW_REPORT_WINDOW"),
    ("blocking_path.py", "\n_UNEXPLAINED_SPEND_TOP_N = ",
     "\n_NEW_ROWS = 6 if _UNEXPLAINED_SPEND_TOP_N else 4", "blocking_path.py:_NEW_ROWS"),
    ("blocking_path.py", "\n_UNEXPLAINED_SPEND_TOP_N = ",
     "\n_NEW_ROW_CAP, _NEW_COL_CAP = 3, 4", "blocking_path.py:_NEW_ROW_CAP"),
    # A pattern record that carries sizing numbers inline declares a report
    # default with no name to document it under.
    ("detectors/opt23_serial_matrix.py", '"model": "parallel-rebalance"',
     '"hit_rate": 0.3, ', "opt23_serial_matrix.py:PATTERN"),
])
def test_unreadable_report_shapes_fail_closed(tmp_path, monkeypatch, relative, anchor,
                                              inserted, message):
    _mutated_scripts(tmp_path, monkeypatch, relative, anchor, inserted)
    with pytest.raises(AssertionError, match=re.escape(message)):
        test_report_defaults_machine_contract_matches_the_engine()


def _stale_legacy_constants() -> list[str]:
    """Legacy entries whose constant is gone; a later constant reusing the
    name would otherwise inherit the exemption without review."""
    stale = []
    for source in sorted(LEGACY_UNDOCUMENTED_CONSTANTS):
        path, symbol = _module(source)
        module_names = {
            target.id
            for node in (_syntax_tree(path).body if path.exists() else [])
            if isinstance(node, (ast.Assign, ast.AnnAssign))
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(target, ast.Name)
        }
        if symbol not in module_names:
            stale.append(source)
    return stale


def test_legacy_inventory_only_names_live_constants():
    assert _stale_legacy_constants() == []
    assert all(reason.strip() for reason in LEGACY_UNDOCUMENTED_CONSTANTS.values())
    assert len(LEGACY_UNDOCUMENTED_CONSTANTS) == sum(
        len(group.split()) for group in _LEGACY_EXEMPTIONS_BY_REASON.values())


def test_removed_legacy_constant_is_reported_stale(tmp_path, monkeypatch):
    _mutated_scripts(tmp_path, monkeypatch, "run.py", "_STEP_TIMEOUT_S =", "_RENAMED")
    assert _stale_legacy_constants() == ["run.py:_STEP_TIMEOUT_S"]


@pytest.mark.parametrize(("symbol", "replacement"), [
    ("_TEXT_WINDOW", "3 * _FETCH_CONCURRENCY"),
    ("_CACHE_DEFAULT_BUDGET_BYTES", "11 * 1024 ** 3"),
    ("_OPT97_DENSE_LOOKBACK", "_dt.timedelta(hours=4)"),
])
def test_reviewed_default_drift_is_rejected(tmp_path, monkeypatch, symbol, replacement):
    scripts = tmp_path / "scripts"
    shutil.copytree(SCRIPTS, scripts, ignore=shutil.ignore_patterns("__pycache__"))
    collector = scripts / "collect_runs.py"
    before = collector.read_text(encoding="utf-8")
    after, count = re.subn(
        rf"^{symbol} = [^\n]+$", f"{symbol} = {replacement}", before, flags=re.MULTILINE)
    assert count == 1
    collector.write_text(after, encoding="utf-8")
    monkeypatch.setitem(globals(), "SCRIPTS", scripts)
    with pytest.raises(AssertionError, match=rf"collect_runs.py:{symbol}"):
        test_report_defaults_machine_contract_matches_the_engine()
