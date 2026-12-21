"""Joint scenarios for supported parallel checks
(`references/wall-clock-methodology.md` §8).

These tests pin the *numbers*, not the vocabulary. Every supported case asserts
the exact seconds the calculator must produce; every unsupported case asserts
the exact rejection code. A test that only matched prose would pass with the
numbers swapped, which is precisely the failure this suite exists to prevent.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import joint_scenario as js  # noqa: E402


# --------------------------------------------------------------------------
# builders
# --------------------------------------------------------------------------

BASIS = "era=e1;runner=ubuntu-latest;population=pr"


def obs(observation_id, durations, *, basis=BASIS, validated=True, residual=0.0,
        runner="ubuntu-latest"):
    names = set(durations)
    return js.GatingObservation(
        observation_id=observation_id,
        basis=basis,
        check_durations=dict(durations),
        concurrency_validated=validated,
        scheduling_residual_s=residual,
        check_attempts={name: f"{observation_id}-{name}#attempt1"
                        for name in names},
        check_runners={name: runner for name in names},
    )


def gating(observations, *, topology="independent_concurrent", basis=BASIS,
           check_names=None):
    if check_names is None:
        check_names = set()
        for o in observations:
            check_names |= set(o.check_durations)
    return js.GatingSet(
        topology=topology,
        check_names=frozenset(check_names),
        basis=basis,
        observations=tuple(observations),
    )


def effect(finding_id, work_id, per_obs, *, basis=BASIS, local=True,
           matrix_resolved=True, reduction_basis="step_p50_measured",
           assumption="modeled: the named step is removed from the job",
           workflow=".github/workflows/ci.yml",
           evidence_refs=("run/1#step/3",)):
    """per_obs: {observation_id: {check_name: (reduction_s, affected_work_s)}}"""
    rows = []
    for oid, checks in per_obs.items():
        for check, (red, work) in checks.items():
            rows.append(js.EffectObservation(
                observation_id=oid, check_name=check,
                reduction_s=red, affected_work_s=work))
    return js.ScenarioEffect(
        finding_id=finding_id,
        workflow=workflow,
        work_id=work_id,
        basis=basis,
        assumption=assumption,
        evidence_refs=tuple(evidence_refs),
        local_runtime_only=local,
        matrix_identity_resolved=matrix_resolved,
        reduction_basis=reduction_basis,
        observations=tuple(rows),
    )


def constant_effect(finding_id, work_id, check, reduction, work, oids,
                    **kw):
    return effect(finding_id, work_id,
                  {oid: {check: (reduction, work)} for oid in oids}, **kw)


# --------------------------------------------------------------------------
# §8 headline counterexample: A=300 / B=299, local reductions 100 each
# --------------------------------------------------------------------------

def _ab_gating(extra=None, n=3):
    rows = []
    for i in range(n):
        d = {"A": 300.0, "B": 299.0}
        if extra:
            d.update(extra)
        rows.append(obs(f"r{i}", d))
    return gating(rows)


def test_ab_pair_individual_1_and_0_joint_100():
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    ea = constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids)
    eb = constant_effect("F-B", "B::npm-test", "B", 100.0, 250.0, oids)

    res = js.evaluate_scenario(g, [ea, eb])
    assert res.supported is True, res.rejection
    assert res.median_t_before_s == 300.0
    assert res.median_t_after_s == 200.0
    assert res.median_delta_s == 100.0
    assert res.individual_delta_s == {"F-A": 1.0, "F-B": 0.0}
    assert res.modeled_check_after_s == {"A": 200.0, "B": 199.0}


def test_capped_stamps_cannot_drive_the_joint_result():
    """The existing capped stamps for this shape are A=1s and B=0s. Feeding
    those as local reductions yields joint 1s, not 100s — so the contract must
    refuse a capped stamp as a reduction basis rather than silently model it."""
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    capped_a = constant_effect("F-A", "A::pytest", "A", 1.0, 250.0, oids)
    capped_b = constant_effect("F-B", "B::npm-test", "B", 0.0, 250.0, oids)

    numeric = js.evaluate_scenario(g, [capped_a, capped_b])
    assert numeric.supported is True
    assert numeric.median_delta_s == 1.0  # the wrong answer, arithmetically

    declared = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 1.0, 250.0, oids,
                        reduction_basis="wall_clock_p50_s"),
        capped_b,
    ])
    assert declared.supported is False
    assert declared.rejection.code == "capped_stamp_not_a_local_reduction"

    uncapped = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids,
                        reduction_basis="wall_clock_uncapped_p50_s"),
        capped_b,
    ])
    assert uncapped.supported is False
    assert uncapped.rejection.code == "capped_stamp_not_a_local_reduction"


def test_unaffected_competitor_at_295_caps_the_joint_saving_at_5():
    g = _ab_gating(extra={"C": 295.0})
    oids = [o.observation_id for o in g.observations]
    ea = constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids)
    eb = constant_effect("F-B", "B::npm-test", "B", 100.0, 250.0, oids)

    res = js.evaluate_scenario(g, [ea, eb])
    assert res.supported is True
    assert res.median_t_before_s == 300.0
    assert res.median_t_after_s == 295.0
    assert res.median_delta_s == 5.0
    assert res.individual_delta_s == {"F-A": 1.0, "F-B": 0.0}


def test_unaffected_competitor_at_300_makes_the_joint_saving_zero():
    g = _ab_gating(extra={"C": 300.0})
    oids = [o.observation_id for o in g.observations]
    ea = constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids)
    eb = constant_effect("F-B", "B::npm-test", "B", 100.0, 250.0, oids)

    res = js.evaluate_scenario(g, [ea, eb])
    assert res.supported is True
    assert res.median_t_before_s == 300.0
    assert res.median_t_after_s == 300.0
    assert res.median_delta_s == 0.0
    # zero savings is an honest, supported answer — it just earns no block
    assert js.select_joint_block(g, [ea, eb]) is None


def test_zero_joint_saving_is_not_a_rejection():
    g = _ab_gating(extra={"C": 300.0})
    oids = [o.observation_id for o in g.observations]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::npm-test", "B", 100.0, 250.0, oids)])
    assert res.rejection is None


# --------------------------------------------------------------------------
# median(max) is not max(median)
# --------------------------------------------------------------------------

def test_median_of_max_differs_from_max_of_median():
    g = gating([
        obs("r0", {"A": 300.0, "B": 100.0}),
        obs("r1", {"A": 100.0, "B": 300.0}),
        obs("r2", {"A": 300.0, "B": 100.0}),
        obs("r3", {"A": 100.0, "B": 300.0}),
    ])
    # per-check medians are both 200s, so max(median) would say 200s
    assert js.median([300.0, 100.0, 300.0, 100.0]) == 200.0
    ea = constant_effect("F-A", "A::s", "A", 50.0, 90.0, ["r0", "r1", "r2", "r3"])
    eb = constant_effect("F-B", "B::s", "B", 50.0, 90.0, ["r0", "r1", "r2", "r3"])
    res = js.evaluate_scenario(g, [ea, eb])
    assert res.supported is True
    # median(max_j d_before) == 300, not 200
    assert res.median_t_before_s == 300.0
    assert res.median_t_after_s == 250.0
    assert res.median_delta_s == 50.0


def test_medians_are_reported_separately_and_need_not_subtract():
    """T_before/T_after/delta are three independent medians. This fixture makes
    median(T_before) - median(T_after) != median(delta) so a renderer that
    subtracts the first two cannot fake the third."""
    g = gating([
        obs("r0", {"A": 100.0, "B": 10.0}),
        obs("r1", {"A": 200.0, "B": 10.0}),
        obs("r2", {"A": 300.0, "B": 10.0}),
    ])
    ea = js.ScenarioEffect(
        finding_id="F-A", workflow=".github/workflows/ci.yml", work_id="A::s",
        basis=BASIS, assumption="modeled", evidence_refs=("e",),
        local_runtime_only=True, matrix_identity_resolved=True,
        reduction_basis="step_p50_measured",
        observations=(
            js.EffectObservation("r0", "A", 90.0, 90.0),
            js.EffectObservation("r1", "A", 10.0, 90.0),
            js.EffectObservation("r2", "A", 20.0, 90.0),
        ))
    eb = constant_effect("F-B", "B::s", "B", 0.0, 5.0, ["r0", "r1", "r2"])
    res = js.evaluate_scenario(g, [ea, eb])
    assert res.supported is True
    assert res.median_t_before_s == 200.0
    assert res.median_t_after_s == 190.0   # after = 10, 190, 280
    assert res.median_delta_s == 20.0      # deltas = 90, 10, 20
    assert res.median_t_before_s - res.median_t_after_s != res.median_delta_s


# --------------------------------------------------------------------------
# matrix legs
# --------------------------------------------------------------------------

def test_matrix_effect_covering_all_legs_versus_one_leg():
    rows = [obs(f"r{i}", {"T (a)": 300.0, "T (b)": 300.0, "T (c)": 300.0,
                          "Lint": 50.0}) for i in range(3)]
    g = gating(rows)
    oids = [o.observation_id for o in g.observations]
    one_leg = effect("F-1", "T::pytest",
                     {oid: {"T (a)": (100.0, 250.0)} for oid in oids})
    lint = constant_effect("F-L", "Lint::eslint", "Lint", 10.0, 40.0, oids)

    res_one = js.evaluate_scenario(g, [one_leg, lint])
    assert res_one.supported is True
    # unaffected sibling legs remain floors at 300s
    assert res_one.median_t_after_s == 300.0
    assert res_one.median_delta_s == 0.0

    all_legs = effect("F-1", "T::pytest",
                      {oid: {"T (a)": (100.0, 250.0),
                             "T (b)": (100.0, 250.0),
                             "T (c)": (100.0, 250.0)} for oid in oids})
    res_all = js.evaluate_scenario(g, [all_legs, lint])
    assert res_all.supported is True
    assert res_all.median_t_after_s == 200.0
    assert res_all.median_delta_s == 100.0


def test_unknown_matrix_mapping_is_rejected():
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    ea = constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids,
                         matrix_resolved=False)
    eb = constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)
    res = js.evaluate_scenario(g, [ea, eb])
    assert res.supported is False
    assert res.rejection.code == "ambiguous_matrix_identity"


def test_effect_naming_a_check_outside_the_gating_set_is_rejected():
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    off = constant_effect("F-X", "X::s", "X", 100.0, 250.0, oids)
    eb = constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)
    res = js.evaluate_scenario(g, [off, eb])
    assert res.supported is False
    assert res.rejection.code == "off_gating_set_check"


# --------------------------------------------------------------------------
# overlap / compatibility
# --------------------------------------------------------------------------

def test_two_findings_touching_the_same_step_are_unsupported():
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    e1 = constant_effect("F-1", "A::pytest", "A", 60.0, 250.0, oids)
    e2 = constant_effect("F-2", "A::pytest", "A", 80.0, 250.0, oids)
    res = js.evaluate_scenario(g, [e1, e2])
    assert res.supported is False
    assert res.rejection.code == "overlapping_affected_work"
    assert res.median_delta_s is None


def test_two_findings_on_different_steps_of_the_same_job_compose():
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    e1 = constant_effect("F-1", "A::install", "A", 60.0, 70.0, oids)
    e2 = constant_effect("F-2", "A::pytest", "A", 41.0, 180.0, oids)
    res = js.evaluate_scenario(g, [e1, e2])
    assert res.supported is True
    assert res.median_t_after_s == 299.0   # A -> 199, B stays 299
    assert res.median_delta_s == 1.0


# --------------------------------------------------------------------------
# topology rejections
# --------------------------------------------------------------------------

@pytest.mark.parametrize("topology,code", [
    ("needs_chain", "unsupported_topology"),
    ("required_aggregator", "unsupported_topology"),
    ("shared_serial_upstream", "unsupported_topology"),
    ("unknown", "unsupported_topology"),
])
def test_non_independent_topologies_are_unsupported(topology, code):
    rows = [obs(f"r{i}", {"A": 300.0, "B": 299.0}) for i in range(3)]
    g = gating(rows, topology=topology)
    oids = [o.observation_id for o in g.observations]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == code
    assert res.median_delta_s is None


def test_relocation_and_other_non_runtime_effects_are_ineligible():
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids, local=False),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "not_local_runtime_only"


# --------------------------------------------------------------------------
# observation-level rejections
# --------------------------------------------------------------------------

def test_missing_competitor_in_one_observation_is_rejected():
    g = gating([
        obs("r0", {"A": 300.0, "B": 299.0}),
        obs("r1", {"A": 300.0}),          # B did not run / was not sampled
        obs("r2", {"A": 300.0, "B": 299.0}),
    ], check_names={"A", "B"})
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "missing_competitor"


def test_missing_attempt_or_runner_identity_is_rejected():
    incomplete = js.GatingObservation(
        observation_id="r0", basis=BASIS,
        check_durations={"A": 300.0, "B": 299.0},
        concurrency_validated=True,
        check_attempts={"A": "1#attempt1"},
        check_runners={"A": "ubuntu-latest", "B": "ubuntu-latest"})
    g = gating([incomplete])
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, ["r0"]),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, ["r0"])])

    assert res.supported is False
    assert res.rejection.code == "missing_observation_identity"


def test_mixed_runner_populations_are_rejected():
    rows = [
        obs("r0", {"A": 300.0, "B": 299.0}),
        obs("r1", {"A": 300.0, "B": 299.0}, runner="macos-latest"),
    ]
    g = gating(rows)
    oids = ["r0", "r1"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])

    assert res.supported is False
    assert res.rejection.code == "mixed_runner_basis"


def test_unvalidated_concurrency_is_rejected():
    rows = [obs("r0", {"A": 300.0, "B": 299.0}, validated=False),
            obs("r1", {"A": 300.0, "B": 299.0}),
            obs("r2", {"A": 300.0, "B": 299.0})]
    g = gating(rows)
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "concurrency_unvalidated"


def test_scheduling_residual_within_tolerance_is_kept_and_disclosed():
    rows = [obs(f"r{i}", {"A": 300.0, "B": 299.0},
                residual=js.CONCURRENCY_TOLERANCE_S) for i in range(3)]
    g = gating(rows)
    oids = [o.observation_id for o in g.observations]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is True
    assert res.median_delta_s == 100.0
    assert res.tolerated_residual_s == js.CONCURRENCY_TOLERANCE_S


def test_scheduling_residual_beyond_tolerance_is_rejected():
    rows = [obs(f"r{i}", {"A": 300.0, "B": 299.0},
                residual=js.CONCURRENCY_TOLERANCE_S + 0.5) for i in range(3)]
    g = gating(rows)
    oids = [o.observation_id for o in g.observations]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "scheduling_residual_exceeds_tolerance"


def test_stale_era_observation_is_rejected():
    rows = [obs("r0", {"A": 300.0, "B": 299.0}),
            obs("r1", {"A": 300.0, "B": 299.0}, basis="era=e0;runner=x;population=pr"),
            obs("r2", {"A": 300.0, "B": 299.0})]
    g = gating(rows)
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "basis_mismatch"


def test_effect_on_a_different_basis_is_rejected():
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids,
                        basis="era=e0;runner=x;population=pr"),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "basis_mismatch"


def test_effect_missing_an_observation_is_insufficient_evidence():
    g = _ab_gating()
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, ["r0", "r1"]),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, ["r0", "r1", "r2"])])
    assert res.supported is False
    assert res.rejection.code == "insufficient_effect_evidence"


def test_no_observations_at_all_is_rejected():
    g = gating([], check_names={"A", "B"})
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, []),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, [])])
    assert res.supported is False
    assert res.rejection.code == "no_matched_observations"


# --------------------------------------------------------------------------
# numeric rejections
# --------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_duration_is_rejected(bad):
    rows = [obs("r0", {"A": bad, "B": 299.0}),
            obs("r1", {"A": 300.0, "B": 299.0}),
            obs("r2", {"A": 300.0, "B": 299.0})]
    g = gating(rows)
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "non_finite_input"


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_non_finite_reduction_is_rejected(bad):
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", bad, 250.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "non_finite_input"


def test_negative_duration_is_rejected():
    rows = [obs("r0", {"A": -1.0, "B": 299.0})] + \
           [obs(f"r{i}", {"A": 300.0, "B": 299.0}) for i in (1, 2)]
    g = gating(rows)
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "negative_input"


def test_negative_reduction_is_rejected():
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", -5.0, 250.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "negative_input"


def test_reduction_exceeding_affected_work_is_rejected():
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 90.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "reduction_exceeds_affected_work"


def test_affected_work_exceeding_the_observed_duration_is_rejected():
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 400.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "affected_work_exceeds_duration"


def test_combined_reduction_beyond_the_job_duration_is_rejected():
    """Two disjoint steps whose combined reduction exceeds the job duration are
    caught by the affected-work budget, which fires before the arithmetic can
    reach a negative post-fix duration: 200s + 150s of work did not happen in a
    300s check, so the reductions were never both admissible."""
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    res = js.evaluate_scenario(g, [
        constant_effect("F-1", "A::install", "A", 200.0, 200.0, oids),
        constant_effect("F-2", "A::pytest", "A", 150.0, 150.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "affected_work_sum_exceeds_duration"


def test_the_negative_post_fix_floor_still_holds_under_the_budget():
    """The budget guard makes a negative post-fix duration unreachable through
    the public entry point, so the floor is pinned where it lives: reductions
    that outrun the observed duration are refused, never clamped to zero."""
    o = obs("r0", {"A": 300.0})
    over = constant_effect("F-1", "A::install", "A", 400.0, 400.0, ["r0"])
    rejection = js._after_durations(o, [over])
    assert isinstance(rejection, js.ScenarioRejection)
    assert rejection.code == "negative_post_fix_duration"


# --------------------------------------------------------------------------
# admission: off-spine vs below-floor
# --------------------------------------------------------------------------

def test_below_floor_required_check_may_enter_a_pair():
    """B never gates on its own (0s individual) but is a gating competitor, so
    it is a legitimate half of a joint scenario."""
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)])
    assert res.individual_delta_s["F-B"] == 0.0
    assert res.supported is True
    assert res.median_delta_s == 100.0


def test_off_spine_finding_cannot_enter_a_pair():
    """A check that is not part of the measured gating set is off the spine;
    it has no competitor semantics and must not join a numeric scenario."""
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    pairs = js.eligible_pairs(g, [
        constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids),
        constant_effect("F-OFF", "Nightly::s", "Nightly", 100.0, 250.0, oids)])
    assert pairs == []


# --------------------------------------------------------------------------
# selection rule
# --------------------------------------------------------------------------

def test_block_renders_only_when_joint_beats_both_individuals():
    g = _ab_gating()
    oids = [o.observation_id for o in g.observations]
    ea = constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids)
    eb = constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)
    chosen = js.select_joint_block(g, [ea, eb])
    assert chosen is not None
    assert chosen.finding_ids == ("F-A", "F-B")
    assert chosen.median_delta_s == 100.0

    # a pair whose joint equals the better individual earns no block
    g2 = gating([obs(f"r{i}", {"A": 300.0, "B": 100.0}) for i in range(3)])
    only_a = constant_effect("F-A", "A::s", "A", 50.0, 250.0, ["r0", "r1", "r2"])
    tiny_b = constant_effect("F-B", "B::s", "B", 10.0, 90.0, ["r0", "r1", "r2"])
    assert js.evaluate_scenario(g2, [only_a, tiny_b]).median_delta_s == 50.0
    assert js.evaluate_scenario(g2, [only_a]).median_delta_s == 50.0
    assert js.select_joint_block(g2, [only_a, tiny_b]) is None


def test_pairs_rank_by_joint_reduction_then_by_stable_finding_ids():
    g = gating([obs(f"r{i}", {"A": 300.0, "B": 299.0, "C": 298.0})
                for i in range(3)])
    oids = [o.observation_id for o in g.observations]
    ea = constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids)
    eb = constant_effect("F-B", "B::s", "B", 100.0, 250.0, oids)
    ec = constant_effect("F-C", "C::s", "C", 100.0, 250.0, oids)
    ranked = js.eligible_pairs(g, [ec, eb, ea])
    # every pair leaves the third check as a floor, so all three tie at 2s/1s;
    # A+B leaves C=298 (2s), A+C leaves B=299 (1s), B+C leaves A=300 (0s)
    assert [r.finding_ids for r in ranked] == [("F-A", "F-B"), ("F-A", "F-C")]
    assert ranked[0].median_delta_s == 2.0
    assert ranked[1].median_delta_s == 1.0


def test_selection_uses_displayed_precision():
    """The 0.4s cut on B never reaches the gate — A still finishes last — so
    the joint saving is 100.0s, exactly what F-A is worth alone. A pair that
    only ties its better half says nothing new and earns no block."""
    g = gating([obs(f"r{i}", {"A": 300.0, "B": 200.0}) for i in range(3)])
    oids = [o.observation_id for o in g.observations]
    ea = constant_effect("F-A", "A::s", "A", 100.0, 250.0, oids)
    eb = constant_effect("F-B", "B::s", "B", 0.4, 90.0, oids)
    joint = js.evaluate_scenario(g, [ea, eb])
    assert joint.median_delta_s == pytest.approx(100.0)
    assert js.select_joint_block(g, [ea, eb]) is None


# --------------------------------------------------------------------------
# artifact contract: what a producer would have to stamp
# --------------------------------------------------------------------------

def test_an_artifact_without_joint_inputs_reports_them_as_absent():
    """Aggregate timing fields never fabricate a joint-scenario contract."""
    doc = {
        "findings": [{"pattern": "OPT73", "affected_jobs": ["A", "B"],
                      "wall_clock_p50_s": 1.0,
                      "wall_clock_uncapped_p50_s": 100.0,
                      "cluster_floor_lever": True}],
        "pr_critical_path": {"populations": [[0.5, [["A", 300.0], ["B", 299.0]]]]},
        "per_workflow_timing": {".github/workflows/ci.yml":
                                {"job_p50": {"A": 300.0, "B": 299.0}}},
    }
    g, effects, rejection = js.load_inputs(doc)
    assert g is None
    assert effects == ()
    assert rejection.code == "contract_inputs_absent"


def test_a_stamped_contract_round_trips_to_the_same_numbers():
    doc = {
        js.JOINT_SCENARIO_INPUTS_KEY: {
            "contract_version": js.SCENARIO_CONTRACT_VERSION,
            "topology": "independent_concurrent",
            "basis": BASIS,
            "check_names": ["A", "B"],
            "observations": [
                {"observation_id": f"r{i}", "basis": BASIS,
                 "check_durations": {"A": 300.0, "B": 299.0},
                 "concurrency_validated": True,
                 "scheduling_residual_s": 0.0,
                 "check_attempts": {"A": f"1{i}#attempt1",
                                    "B": f"2{i}#attempt1"},
                 "check_runners": {"A": "ubuntu-latest",
                                   "B": "ubuntu-latest"}} for i in range(3)],
            "effects": [
                {"finding_id": "F-A", "workflow": ".github/workflows/ci.yml",
                 "work_id": "A::pytest", "basis": BASIS,
                 "assumption": "modeled", "evidence_refs": ["e1"],
                 "local_runtime_only": True, "matrix_identity_resolved": True,
                 "reduction_basis": "step_p50_measured",
                 "observations": [
                     {"observation_id": f"r{i}", "check_name": "A",
                      "reduction_s": 100.0, "affected_work_s": 250.0}
                     for i in range(3)]},
                {"finding_id": "F-B", "workflow": ".github/workflows/ci.yml",
                 "work_id": "B::npm", "basis": BASIS,
                 "assumption": "modeled", "evidence_refs": ["e2"],
                 "local_runtime_only": True, "matrix_identity_resolved": True,
                 "reduction_basis": "step_p50_measured",
                 "observations": [
                     {"observation_id": f"r{i}", "check_name": "B",
                      "reduction_s": 100.0, "affected_work_s": 250.0}
                     for i in range(3)]},
            ],
        }
    }
    g, effects, rejection = js.load_inputs(doc)
    assert rejection is None
    res = js.evaluate_scenario(g, effects)
    assert res.median_delta_s == 100.0
    assert res.median_t_before_s == 300.0
    assert res.median_t_after_s == 200.0


def test_a_future_contract_version_is_not_interpreted():
    doc = {js.JOINT_SCENARIO_INPUTS_KEY: {
        "contract_version": js.SCENARIO_CONTRACT_VERSION + 1,
        "topology": "independent_concurrent", "basis": BASIS,
        "check_names": ["A"], "observations": [], "effects": []}}
    g, effects, rejection = js.load_inputs(doc)
    assert g is None
    assert rejection.code == "unsupported_contract_version"


def test_the_missing_producer_evidence_is_named_in_the_module():
    """The stop condition is part of the contract: name the fields a producer
    would have to add, so a later adapter has a target instead of a guess."""
    missing = js.MISSING_PRODUCER_EVIDENCE
    assert isinstance(missing, tuple) and len(missing) == 4
    assert all(isinstance(m, str) and m.strip() for m in missing)


# --------------------------------------------------------------------------
# attribution identity: a numeric result may not rest on unnamed or
# indistinguishable findings, work, evidence or workflows
# --------------------------------------------------------------------------

def test_duplicate_finding_ids_are_rejected():
    """Two effects sharing one id collapse into a single solo entry, so the
    admission rule compares the joint saving against one half and not both."""
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-DUP", "A::pytest", "A", 100.0, 250.0, oids),
        constant_effect("F-DUP", "B::npm-test", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "duplicate_finding_id"


def test_duplicate_finding_ids_do_not_reach_block_selection():
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    assert js.select_joint_block(g, [
        constant_effect("F-DUP", "A::pytest", "A", 100.0, 250.0, oids),
        constant_effect("F-DUP", "B::npm-test", "B", 100.0, 250.0, oids)]) is None


def test_every_supported_pair_carries_one_individual_per_finding():
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::npm-test", "B", 100.0, 250.0, oids)])
    assert res.supported is True
    assert len(res.individual_delta_s) == len(res.finding_ids) == 2


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_finding_id_is_rejected(blank):
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect(blank, "A::pytest", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::npm-test", "B", 100.0, 250.0, oids)])
    assert res.rejection.code == "missing_finding_id"


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_work_identity_is_rejected(blank):
    """Unknown work is not disjoint work: an effect with no work id would key
    the overlap check differently from a named step on the same check and be
    summed with the alternative it may actually be."""
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", blank, "A", 60.0, 250.0, oids),
        constant_effect("F-B", "A::pytest", "A", 80.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "missing_work_identity"


def test_missing_evidence_refs_are_rejected():
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids,
                        evidence_refs=()),
        constant_effect("F-B", "B::npm-test", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "missing_evidence_refs"


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_workflow_identity_is_rejected(blank):
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids,
                        workflow=blank),
        constant_effect("F-B", "B::npm-test", "B", 100.0, 250.0, oids)])
    assert res.rejection.code == "missing_workflow_identity"


def test_one_check_name_claimed_by_two_workflows_is_rejected():
    """Gating durations are keyed by check name. Two workflows with a check of
    the same name are two different checks sharing one duration entry, so
    summing both reductions onto it invents a saving that does not exist."""
    g = gating([obs(f"r{i}", {"test": 300.0, "B": 299.0}) for i in range(3)])
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "test::pytest", "test", 100.0, 250.0, oids,
                        workflow=".github/workflows/ci.yml"),
        constant_effect("F-B", "test::npm", "test", 100.0, 250.0, oids,
                        workflow=".github/workflows/release.yml")])
    assert res.supported is False
    assert res.rejection.code == "ambiguous_check_identity"


def test_two_workflows_keep_composing_on_checks_of_different_names():
    """The identity guard refuses conflation, not cross-workflow scenarios."""
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids,
                        workflow=".github/workflows/ci.yml"),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids,
                        workflow=".github/workflows/release.yml")])
    assert res.supported is True
    assert res.median_delta_s == 100.0


# --------------------------------------------------------------------------
# the displayed-precision admission rule, the disclosed residual, and the
# affected-work budget of a single check
# --------------------------------------------------------------------------

def test_a_pair_that_only_beats_its_half_below_display_precision_is_refused():
    """Joint 1.4s against a best half of 1.2s is a 0.2s improvement the report
    cannot print. Both round to 1s, so the pair says nothing the single finding
    did not already say and earns no block."""
    g = gating([obs(f"r{i}", {"A": 300.0, "B": 298.8}) for i in range(3)])
    oids = ["r0", "r1", "r2"]
    ea = constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids)
    eb = constant_effect("F-B", "B::npm", "B", 0.2, 250.0, oids)

    res = js.evaluate_scenario(g, [ea, eb])
    assert res.supported is True
    assert res.median_delta_s == pytest.approx(1.4)
    assert res.individual_delta_s["F-A"] == pytest.approx(1.2)
    assert res.individual_delta_s["F-B"] == pytest.approx(0.0)

    # 1.4 > 1.2 arithmetically, 1s vs 1s at the precision the reader sees
    assert js.select_joint_block(g, [ea, eb]) is None


def test_the_disclosed_residual_is_the_largest_one_tolerated():
    """The reader is told the worst skew the scenario absorbed, not the best."""
    g = gating([
        obs("r0", {"A": 300.0, "B": 299.0}, residual=0.0),
        obs("r1", {"A": 300.0, "B": 299.0}, residual=2.0),
        obs("r2", {"A": 300.0, "B": 299.0}, residual=5.0),
    ])
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)])
    assert res.supported is True
    assert res.tolerated_residual_s == 5.0


def test_affected_work_summed_over_one_check_may_not_exceed_its_duration():
    """Two effects with different work ids that each claim 250s of a 300s check
    cannot both be telling the truth: 500s of disjoint work did not happen in
    300s. Summing their reductions would double-count one region of the job."""
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "A::npm", "A", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "affected_work_sum_exceeds_duration"


def test_disjoint_work_that_fits_inside_the_check_still_composes():
    """The budget guard refuses double-counting, not composition."""
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-1", "A::install", "A", 60.0, 70.0, oids),
        constant_effect("F-2", "A::pytest", "A", 41.0, 180.0, oids)])
    assert res.supported is True
    assert res.modeled_check_after_s["A"] == 199.0


# --------------------------------------------------------------------------
# degenerate populations
# --------------------------------------------------------------------------

def test_a_single_matched_observation_is_supported():
    g = gating([obs("r0", {"A": 300.0, "B": 299.0})])
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, ["r0"]),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, ["r0"])])
    assert res.supported is True
    assert res.n_observations == 1
    assert res.median_delta_s == 100.0


def test_a_scenario_with_no_effects_saves_nothing():
    g = _ab_gating()
    res = js.evaluate_scenario(g, [])
    assert res.supported is True
    assert res.finding_ids == ()
    assert res.median_t_before_s == 300.0
    assert res.median_t_after_s == 300.0
    assert res.median_delta_s == 0.0


# --------------------------------------------------------------------------
# an undeclared competitor may not be dropped out of the gate maximum
# --------------------------------------------------------------------------

def test_a_competitor_absent_from_the_declared_gating_set_is_rejected():
    """The gating set is the fixed list of competitors. An observation that
    timed a check the set never declared is evidence of a check that competes
    for the gate, and taking `max` over the declared names alone would silently
    drop it: C at 290s never competes, and the pair is credited with 100s it
    would not get. §8 keeps every gating competitor."""
    rows = [obs(f"r{i}", {"A": 300.0, "B": 299.0, "C": 290.0}) for i in range(3)]
    g = gating(rows, check_names={"A", "B"})
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "undeclared_competitor"
    assert res.median_delta_s is None


def test_a_declared_competitor_still_caps_the_joint_saving():
    """The guard refuses undeclared checks, not extra competitors: declare C
    and the same observations produce the honest 10s, not 100s."""
    rows = [obs(f"r{i}", {"A": 300.0, "B": 299.0, "C": 290.0}) for i in range(3)]
    g = gating(rows, check_names={"A", "B", "C"})
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)])
    assert res.supported is True
    assert res.median_delta_s == 10.0


# --------------------------------------------------------------------------
# the capped-stamp refusal reads the basis, not an exact string match
# --------------------------------------------------------------------------

@pytest.mark.parametrize("basis", [
    "derived from wall_clock_p50_s",
    "Derived From Wall_Clock_P50_S.",
    "wall-clock-p50-s",
    "computed from the finding's wall_clock_uncapped_p50_s",
    "cluster_floor_lever (per leg)",
    "runner_min_saving / n_runs",
    "chain_win_s, apportioned",
])
def test_a_paraphrased_capped_stamp_is_still_refused(basis):
    """The single most important refusal in the module cannot be exact-match:
    a producer that writes `derived from wall_clock_p50_s` is declaring the
    same already-capped merge-wait saving, and letting it through produces a
    joint number two orders of magnitude wrong."""
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids,
                        reduction_basis=basis),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "capped_stamp_not_a_local_reduction"


@pytest.mark.parametrize("basis", [
    "step_p50_measured",
    "pr_critical_path.chain_facts.member_spans_s",
    "measured step span, wall clock, p50 across the matched attempts",
])
def test_a_legitimate_reduction_basis_is_not_swept_up(basis):
    """The refusal is scoped to the capped stamps themselves. A per-observation
    measured step basis — including one that merely shares a word with a capped
    field — is exactly what the contract asks a producer for."""
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids,
                        reduction_basis=basis),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)])
    assert res.supported is True, res.rejection
    assert res.median_delta_s == 100.0


# --------------------------------------------------------------------------
# the rejection vocabulary is a closed, pinned set
# --------------------------------------------------------------------------

def _raw_effect(finding_id, work_id, rows, **kw):
    """A ScenarioEffect built from explicit EffectObservation rows, so a test
    can state a shape the keyed builder cannot express."""
    fields = dict(
        workflow=".github/workflows/ci.yml", basis=BASIS,
        assumption="modeled", evidence_refs=("e",),
        local_runtime_only=True, matrix_identity_resolved=True,
        reduction_basis="step_p50_measured")
    fields.update(kw)
    return js.ScenarioEffect(finding_id=finding_id, work_id=work_id,
                             observations=tuple(rows), **fields)


def _observed_rejection_codes():
    """Drive every rejection path in the module and collect the codes it
    produced. Kept next to the exported set so a renamed code shows up as a
    mismatch rather than as a literal nobody reads."""
    codes = set()

    def note(res):
        assert res.supported is False, res
        codes.add(res.rejection.code)

    good = [obs(f"r{i}", {"A": 300.0, "B": 299.0}) for i in range(3)]
    oids = ["r0", "r1", "r2"]

    def pair(**kw):
        return [constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids, **kw),
                constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)]

    # gating-set rejections
    note(js.evaluate_scenario(gating(good, topology="needs_chain"), pair()))
    note(js.evaluate_scenario(gating([], check_names={"A"}), []))
    note(js.evaluate_scenario(
        gating([obs("r0", {"A": 300.0}), obs("r0", {"A": 300.0})]),
        [constant_effect("F-A", "A::s", "A", 1.0, 2.0, ["r0"])]))
    note(js.evaluate_scenario(gating(
        [obs("r0", {"A": 300.0, "B": 299.0}, basis="era=e0")] + good[1:]),
        pair()))
    note(js.evaluate_scenario(gating(
        [obs("r0", {"A": float("nan"), "B": 299.0})] + good[1:]), pair()))
    note(js.evaluate_scenario(gating(
        [obs("r0", {"A": -1.0, "B": 299.0})] + good[1:]), pair()))
    note(js.evaluate_scenario(gating(
        [obs("r0", {"A": 300.0})] + good[1:], check_names={"A", "B"}), pair()))
    note(js.evaluate_scenario(gating(
        [obs("r0", {"A": 300.0, "B": 299.0}, validated=False)] + good[1:]),
        pair()))
    note(js.evaluate_scenario(gating(
        [obs("r0", {"A": 300.0, "B": 299.0}, residual=99.0)] + good[1:]),
        pair()))
    note(js.evaluate_scenario(gating([
        js.GatingObservation(
            observation_id="r0", basis=BASIS,
            check_durations={"A": 300.0, "B": 299.0},
            concurrency_validated=True)]), pair()))
    note(js.evaluate_scenario(gating([
        obs("r0", {"A": 300.0, "B": 299.0}),
        obs("r1", {"A": 300.0, "B": 299.0}, runner="macos-latest"),
    ]), pair()))
    note(js.evaluate_scenario(gating(
        [obs(f"r{i}", {"A": 300.0, "B": 299.0, "C": 290.0}) for i in range(3)],
        check_names={"A", "B"}), pair()))

    # effect-identity rejections
    g = gating(good)
    note(js.evaluate_scenario(g, [
        constant_effect("", "A::pytest", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)]))
    note(js.evaluate_scenario(g, [
        constant_effect("F-D", "A::pytest", "A", 100.0, 250.0, oids),
        constant_effect("F-D", "B::npm", "B", 100.0, 250.0, oids)]))
    note(js.evaluate_scenario(g, pair(workflow="")))
    note(js.evaluate_scenario(g, [
        constant_effect("F-A", "", "A", 100.0, 250.0, oids),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)]))
    note(js.evaluate_scenario(g, pair(evidence_refs=())))
    note(js.evaluate_scenario(
        gating([obs(f"r{i}", {"test": 300.0, "B": 299.0}) for i in range(3)]), [
            constant_effect("F-A", "test::a", "test", 100.0, 250.0, oids,
                            workflow=".github/workflows/ci.yml"),
            constant_effect("F-B", "test::b", "test", 100.0, 250.0, oids,
                            workflow=".github/workflows/release.yml")]))

    # effect-eligibility rejections
    note(js.evaluate_scenario(g, pair(local=False)))
    note(js.evaluate_scenario(g, pair(matrix_resolved=False)))
    note(js.evaluate_scenario(g, pair(reduction_basis="   ")))
    note(js.evaluate_scenario(g, pair(reduction_basis="wall_clock_p50_s")))
    note(js.evaluate_scenario(g, pair(assumption="  ")))
    note(js.evaluate_scenario(g, [
        constant_effect("F-X", "X::s", "X", 100.0, 250.0, oids),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)]))
    note(js.evaluate_scenario(g, [_raw_effect("F-A", "A::pytest", [
        js.EffectObservation(o, "A", 1.0, 2.0) for o in oids] + [
        js.EffectObservation("r0", "A", 1.0, 2.0)])]))
    note(js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, ["r0", "r1"]),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)]))
    note(js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 90.0, oids),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)]))
    note(js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 400.0, oids),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)]))
    note(js.evaluate_scenario(g, [
        constant_effect("F-1", "A::pytest", "A", 60.0, 100.0, oids),
        constant_effect("F-2", "A::pytest", "A", 80.0, 100.0, oids)]))
    note(js.evaluate_scenario(g, [
        constant_effect("F-1", "A::install", "A", 100.0, 250.0, oids),
        constant_effect("F-2", "A::pytest", "A", 100.0, 250.0, oids)]))

    # arithmetic floor, reachable only through the private helper
    floor = js._after_durations(
        obs("r0", {"A": 300.0}),
        [constant_effect("F-1", "A::s", "A", 400.0, 400.0, ["r0"])])
    codes.add(floor.code)

    # artifact-loading rejections
    for doc in ({},
                {js.JOINT_SCENARIO_INPUTS_KEY: {
                    "contract_version": js.SCENARIO_CONTRACT_VERSION + 1}},
                {js.JOINT_SCENARIO_INPUTS_KEY: {
                    "contract_version": js.SCENARIO_CONTRACT_VERSION,
                    "topology": "independent_concurrent", "basis": BASIS,
                    "check_names": ["A"], "observations": [],
                    "effects": [{"finding_id": "F-A", "observations": [
                        {"observation_id": "r0", "check_name": "A"}]}]}}):
        _, _, rejection = js.load_inputs(doc)
        codes.add(rejection.code)

    return codes


def test_the_exported_rejection_codes_are_exactly_the_ones_the_module_emits():
    """`code` is a bare string, so a typo or a silent rename would produce a
    rejection nothing tests and no caller can branch on. The exported set is
    the vocabulary; this pins that it is neither larger nor smaller than what
    the module actually produces."""
    assert _observed_rejection_codes() == set(js.REJECTION_CODES)


def test_the_rejection_vocabulary_size_is_pinned():
    assert len(js.REJECTION_CODES) == 34
    assert all(isinstance(c, str) and c.strip() for c in js.REJECTION_CODES)


def test_an_unenumerated_rejection_code_cannot_be_constructed():
    """A new refusal has to be added to the exported vocabulary in the same
    edit, or it fails the moment it fires."""
    with pytest.raises(ValueError):
        js.ScenarioRejection("a_code_nobody_declared", "detail")
    for code in sorted(js.REJECTION_CODES):
        assert js.ScenarioRejection(code, "detail").code == code


# --------------------------------------------------------------------------
# the capped-stamp refusal reads a camelCased field name too
# --------------------------------------------------------------------------

@pytest.mark.parametrize("basis", [
    "wallClockP50S",
    "wallClockP50s",
    "derived from the finding's wallClockUncappedP50s",
    "runnerMinSaving / n_runs",
    "chainWinS, apportioned",
    "clusterFloorLever (per leg)",
])
def test_a_camel_cased_capped_stamp_is_still_refused(basis):
    """A producer stamping JSON writes `wallClockP50s`, not `wall_clock_p50_s`.
    That is the same already-capped merge-wait saving under a different casing
    convention, and letting it through produces the two-orders-of-magnitude
    wrong joint number the whole refusal exists to prevent."""
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids,
                        reduction_basis=basis),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)])
    assert res.supported is False
    assert res.rejection.code == "capped_stamp_not_a_local_reduction"


@pytest.mark.parametrize("basis", [
    "affected_step_p50_s",
    "stepP50Measured",
    "chain_facts.member_spans_s",
    "modeled local saving per observation, measured from the job log",
    "per-observation wall clock of the affected step, uncapped by any stamp",
])
def test_camel_case_splitting_does_not_sweep_up_a_legitimate_basis(basis):
    """Widening the match must not cost the module its usability: a basis that
    merely shares a word — or a camelCased legitimate field — still admits."""
    g = _ab_gating()
    oids = ["r0", "r1", "r2"]
    res = js.evaluate_scenario(g, [
        constant_effect("F-A", "A::pytest", "A", 100.0, 250.0, oids,
                        reduction_basis=basis),
        constant_effect("F-B", "B::npm", "B", 100.0, 250.0, oids)])
    assert res.supported is True, res.rejection
    assert res.median_delta_s == 100.0


# --------------------------------------------------------------------------
# a malformed artifact is refused by code, never by traceback
# --------------------------------------------------------------------------

def test_an_out_of_range_json_integer_is_a_named_refusal_not_a_traceback():
    """JSON carries arbitrary-precision integers, so a findings artifact can
    hold a duration `float()` cannot represent. `load_inputs` promises a named
    rejection a caller can branch on; an escaping OverflowError is a traceback
    instead of a refusal."""
    doc = {js.JOINT_SCENARIO_INPUTS_KEY: {
        "contract_version": js.SCENARIO_CONTRACT_VERSION,
        "topology": js.SUPPORTED_TOPOLOGY, "basis": BASIS,
        "check_names": ["A"],
        "observations": [{"observation_id": "r0", "basis": BASIS,
                          "check_durations": {"A": 10 ** 400},
                          "concurrency_validated": True}],
        "effects": []}}
    gating_set, effects, rejection = js.load_inputs(doc)
    assert gating_set is None
    assert effects == ()
    assert rejection.code == "malformed_contract_inputs"


# --- required-check ladder (#599) ---------------------------------------------------------


def _ladder(rows, required=("a", "b"), optional=()):
    return js.required_finish_ladder(rows, set(required), set(optional))


def test_required_ladder_tie_threshold_is_strictly_below_ten_seconds():
    assert _ladder([{"a": 60.0, "b": 50.1}])["tied"] is True
    assert _ladder([{"a": 60.0, "b": 50.0}])["tied"] is False


def test_required_ladder_tie_threshold_grows_to_ten_percent_of_the_last_check():
    assert _ladder([{"a": 200.0, "b": 185.0}])["tied"] is True
    assert _ladder([{"a": 200.0, "b": 180.0}])["tied"] is False


def test_required_ladder_shows_three_checks_and_counts_co_last_checks():
    ladder = _ladder([{"a": 9.0, "b": 9.0, "c": 5.0, "d": 1.0}],
                     required=("a", "b", "c", "d"))
    assert [row["check"] for row in ladder["checks"]] == ["a", "b", "c"]
    assert [row["last_n"] for row in ladder["checks"]] == [1, 1, 0]
    assert [row["gap_s"] for row in ladder["checks"]] == [None, 0.0, 4.0]


def test_required_ladder_drops_incomplete_rows_and_keeps_only_late_optional_checks():
    ladder = _ladder([{"a": 10.0, "b": 8.0, "late": 15.0, "early": 3.0},
                      {"a": 10.0, "late": 30.0}], optional=("late", "early"))
    assert ladder["sample_n"] == 1
    assert ladder["late_optional"] == [
        {"check": "late", "median_after_required_s": 5.0, "observed_n": 1}]
    assert _ladder([{"a": 10.0}]) is None


def test_required_solo_caps_give_the_gap_to_the_last_check_only():
    ladder = _ladder([{"a": 10.0, "b": 7.0, "c": 1.0}], required=("a", "b", "c"))
    assert js.required_solo_caps(ladder, {"a", "b", "c"}) == {"a": 3.0, "b": 0.0, "c": 0.0}
    assert js.required_solo_caps(_ladder([{"a": 1.0}], required=("a",)), {"a"}) == {}
