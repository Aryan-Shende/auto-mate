"""Rule-based tier/effort routing. Pure functions: no I/O, no engine-specific names.

The orchestrator asks for a tier; the executor adapter turns it into model/effort flags
using ``routing.tiers`` from config. Spend is bounded separately by remaining task budget.
"""

from __future__ import annotations

from auto_mate.config import RoutingConfig
from auto_mate.models import Effort, Model, Plan, Tier

TIERS = [Tier.ECONOMY, Tier.STANDARD, Tier.DEEP]
EFFORTS = [Effort.LOW, Effort.MEDIUM, Effort.HIGH, Effort.XHIGH, Effort.MAX]
_COMPLEXITY_RANK = {"low": 0, "medium": 1, "high": 2}

LONG_TASK_CHARS = 1200
MANY_CRITERIA = 8


class Route(Model):
    tier: Tier
    effort: Effort | None
    reason: str


def _higher(a: Tier, b: Tier) -> Tier:
    return TIERS[max(TIERS.index(a), TIERS.index(b))]


def _cap(tier: Tier, cfg: RoutingConfig) -> Tier:
    return TIERS[min(TIERS.index(tier), TIERS.index(cfg.max_tier))]


def route_planner(cfg: RoutingConfig, description: str, criteria: list[str]) -> Route:
    """Chosen before any complexity estimate exists, from cheap signals only."""
    tier, why = cfg.planner_floor, "planner floor"
    if len(description) > LONG_TASK_CHARS or len(criteria) >= MANY_CRITERIA:
        tier, why = Tier.DEEP, f"large request ({len(description)} chars, {len(criteria)} criteria)"
    tier = _higher(tier, cfg.security_floor)  # the investigation judges security
    return Route(tier=_cap(tier, cfg), effort=None, reason=why)


def failure_signature(failed_checks: list[str], failed_gates: list[str]) -> frozenset[str]:
    return frozenset([f"check:{c}" for c in failed_checks] + [f"gate:{g}" for g in failed_gates])


def route_implementer(cfg: RoutingConfig, plan: Plan, failures: list[frozenset[str]]) -> Route:
    """``failures`` holds one signature per earlier failed iteration, oldest first."""
    rank = max([_COMPLEXITY_RANK[plan.overall_complexity], *(_COMPLEXITY_RANK[s.complexity] for s in plan.steps)])
    base_tier = TIERS[rank]  # complexity low/medium/high lines up with economy/standard/deep
    reason = f"plan complexity {base_tier.value}"
    if not failures:
        return Route(tier=_cap(base_tier, cfg), effort=None, reason=reason)

    repeated = len(failures) >= 2 and failures[-1] == failures[-2] and bool(failures[-1])
    steps = len(failures)
    if repeated:
        tier, effort_bump = Tier.DEEP, max(0, steps - 1)
        reason += f"; identical failure repeated ({sorted(failures[-1])}) -> deep"
        floor_effort = Effort.HIGH
    else:
        raw = TIERS.index(base_tier) + steps
        tier = TIERS[min(raw, len(TIERS) - 1)]
        effort_bump = max(0, raw - (len(TIERS) - 1))
        reason += f"; escalated after {steps} failed iteration(s)"
        floor_effort = None
    tier = _cap(tier, cfg)
    effort = _bumped_effort(cfg, tier, effort_bump, floor_effort)
    return Route(tier=tier, effort=effort, reason=reason)


def _bumped_effort(cfg: RoutingConfig, tier: Tier, bump: int, floor: Effort | None) -> Effort | None:
    base = cfg.tiers[tier].effort
    index = EFFORTS.index(base) + bump
    if floor is not None:
        index = max(index, EFFORTS.index(floor))
    index = min(index, len(EFFORTS) - 1)
    return EFFORTS[index] if EFFORTS[index] != base else None


def route_verifier(cfg: RoutingConfig, implementer: Route) -> Route:
    """A weaker model never signs off on a stronger one's work, and the verifier is never below the security floor."""
    tier = _higher(implementer.tier, cfg.security_floor)
    floored = tier is not implementer.tier
    return Route(
        tier=_cap(tier, cfg),
        effort=None,
        reason=f"verifier tier >= implementer tier ({implementer.tier.value})" + (f" and security floor ({cfg.security_floor.value})" if floored else ""),
    )
