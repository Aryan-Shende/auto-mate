"""Unit tests: tier/effort routing policy."""

from __future__ import annotations

import pytest

from auto_mate.config import RoutingConfig
from auto_mate.models import Effort, Plan, PlanStep, Tier
from auto_mate.routing import (
    Route,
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


# ------------------------------------------------------------ the security floor


def test_the_investigation_never_runs_below_the_security_floor_even_if_the_planner_floor_is_lower():
    low_planner = RoutingConfig(planner_floor=Tier.ECONOMY, security_floor=Tier.STANDARD)
    assert route_planner(low_planner, "small task", ["a"]).tier is Tier.STANDARD
    assert route_planner(RoutingConfig(planner_floor=Tier.ECONOMY, security_floor=Tier.ECONOMY), "small task", ["a"]).tier is Tier.ECONOMY  # opt-out is explicit
    assert route_planner(RoutingConfig(planner_floor=Tier.STANDARD, security_floor=Tier.DEEP), "small task", ["a"]).tier is Tier.DEEP


def test_the_verifier_is_at_least_the_implementer_and_at_least_the_security_floor():
    economy = Route(tier=Tier.ECONOMY, effort=None, reason="x")
    deep = Route(tier=Tier.DEEP, effort=None, reason="x")
    assert route_verifier(CFG, economy).tier is Tier.STANDARD and "security floor" in route_verifier(CFG, economy).reason
    assert route_verifier(CFG, deep).tier is Tier.DEEP and "security floor" not in route_verifier(CFG, deep).reason  # already above it
    no_floor = RoutingConfig(security_floor=Tier.ECONOMY)
    assert route_verifier(no_floor, economy).tier is Tier.ECONOMY
    assert route_verifier(RoutingConfig(security_floor=Tier.DEEP), economy).tier is Tier.DEEP


def test_the_floor_can_never_push_a_tier_above_max_tier():
    capped = RoutingConfig(max_tier=Tier.STANDARD, security_floor=Tier.STANDARD)
    assert route_planner(capped, "x" * 2000, []).tier is Tier.STANDARD  # a large request wants deep; the cap still wins
    assert route_verifier(capped, Route(tier=Tier.DEEP, effort=None, reason="x")).tier is Tier.STANDARD
