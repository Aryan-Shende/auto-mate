"""Unit tests: tier/effort routing policy."""

from __future__ import annotations

import pytest

from loop_engineering.config import RoutingConfig
from loop_engineering.models import Effort, Plan, PlanStep, Tier
from loop_engineering.routing import (
    failure_signature,
    route_implementer,
    route_planner,
    route_verifier,
)

CFG = RoutingConfig()


def plan(overall="medium", *steps) -> Plan:
    return Plan(
        summary="s",
        acceptance_criteria=["c"],
        steps=[PlanStep(description="d", complexity=c) for c in (steps or ("medium",))],
        overall_complexity=overall,
    )


def test_planner_starts_at_the_floor_and_goes_deep_for_large_requests():
    assert route_planner(CFG, "small task", ["a"]).tier is Tier.STANDARD
    assert route_planner(CFG, "x" * 1300, ["a"]).tier is Tier.DEEP
    assert route_planner(CFG, "small task", [str(i) for i in range(8)]).tier is Tier.DEEP


@pytest.mark.parametrize(
    ("overall", "steps", "expected"),
    [("low", ("low",), Tier.ECONOMY), ("medium", ("low", "medium"), Tier.STANDARD), ("low", ("low", "high"), Tier.DEEP), ("high", ("low",), Tier.DEEP)],
)
def test_implementer_tier_follows_the_highest_rated_step(overall, steps, expected):
    route = route_implementer(CFG, plan(overall, *steps), [])
    assert route.tier is expected and route.effort is None


def test_each_failed_iteration_escalates_one_tier_then_effort():
    p = plan("low", "low")
    a, b, c, d = (frozenset({f"check:{n}"}) for n in "abcd")
    assert route_implementer(CFG, p, [a]).tier is Tier.STANDARD
    assert route_implementer(CFG, p, [a, b]).tier is Tier.DEEP
    top = route_implementer(CFG, p, [a, b, c])
    assert top.tier is Tier.DEEP and top.effort is Effort.XHIGH
    assert route_implementer(CFG, p, [a, b, c, d]).effort is Effort.MAX


def test_repeated_identical_failure_jumps_straight_to_deep_with_high_effort():
    sig = failure_signature(["tests"], [])
    route = route_implementer(CFG, plan("low", "low"), [sig, sig])
    assert route.tier is Tier.DEEP and route.effort in (Effort.HIGH, Effort.XHIGH)
    assert "repeated" in route.reason


def test_different_failures_are_not_treated_as_repeats():
    route = route_implementer(CFG, plan("low", "low"), [failure_signature(["tests"], []), failure_signature(["lint"], [])])
    assert "repeated" not in route.reason


def test_max_tier_is_never_exceeded():
    capped = RoutingConfig(max_tier=Tier.STANDARD)
    sig = failure_signature(["tests"], [])
    assert route_implementer(capped, plan("high", "high"), []).tier is Tier.STANDARD
    assert route_implementer(capped, plan("low", "low"), [sig, sig]).tier is Tier.STANDARD
    assert route_planner(capped, "x" * 2000, []).tier is Tier.STANDARD


def test_verifier_is_never_weaker_than_the_implementer():
    for tier in Tier:
        impl = route_implementer(CFG, plan("low", "low"), [frozenset({"x"})] * (list(Tier).index(tier)))
        assert list(Tier).index(route_verifier(CFG, impl).tier) >= list(Tier).index(impl.tier)


def test_failure_signature_is_order_insensitive_and_distinguishes_kinds():
    assert failure_signature(["a", "b"], ["g"]) == failure_signature(["b", "a"], ["g"])
    assert failure_signature(["x"], []) != failure_signature([], ["x"])
