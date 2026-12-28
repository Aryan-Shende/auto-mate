"""Task state machine: the single source of truth for legal transitions."""

from __future__ import annotations

from auto_mate.errors import InvalidTransition
from auto_mate.models import TaskStatus as S

_ABORT = {S.FAILED, S.CANCELLED}

TRANSITIONS: dict[S, frozenset[S]] = {
    S.CREATED: frozenset({S.PLANNING} | _ABORT),
    # There is deliberately no PLANNING -> IMPLEMENTING edge: the only way into implementation is a human approving
    # the investigation at AWAITING_PLAN_APPROVAL (a test pins this).
    S.PLANNING: frozenset({S.AWAITING_PLAN_APPROVAL} | _ABORT),
    # From the gate: approve -> IMPLEMENTING (first approval or a revision) or VERIFYING (a scope extension, whose work
    # is already in the worktree); revise -> PLANNING; reject/cancel -> CANCELLED.
    S.AWAITING_PLAN_APPROVAL: frozenset({S.IMPLEMENTING, S.VERIFYING, S.PLANNING} | _ABORT),
    # IMPLEMENTING -> ITERATING: the implementer's reply was malformed even after its repair attempt,
    # so there is nothing to verify and the loop goes straight to the next iteration.
    # IMPLEMENTING -> AWAITING_PLAN_APPROVAL: the work went beyond the approved scope; a human must approve that.
    S.IMPLEMENTING: frozenset({S.VERIFYING, S.ITERATING, S.AWAITING_PLAN_APPROVAL} | _ABORT),
    S.VERIFYING: frozenset({S.EVALUATING} | _ABORT),
    S.EVALUATING: frozenset({S.ITERATING, S.AWAITING_APPROVAL} | _ABORT),
    S.ITERATING: frozenset({S.IMPLEMENTING} | _ABORT),
    S.AWAITING_APPROVAL: frozenset({S.COMPLETED} | _ABORT),
    S.COMPLETED: frozenset(),
    S.FAILED: frozenset(),
    S.CANCELLED: frozenset(),
}

# Explicit recovery (``resume``) may re-enter an active phase from FAILED only.
RECOVERABLE_FROM: frozenset[S] = frozenset({S.FAILED})
RECOVERY_TARGETS: frozenset[S] = frozenset(
    {S.PLANNING, S.IMPLEMENTING, S.VERIFYING, S.EVALUATING, S.ITERATING}
)


def check_transition(current: S, target: S, *, recovery: bool = False) -> None:
    if recovery:
        if current in RECOVERABLE_FROM and target in RECOVERY_TARGETS:
            return
        raise InvalidTransition(f"cannot recover {current} into {target}")
    if target not in TRANSITIONS[current]:
        raise InvalidTransition(f"illegal transition {current} -> {target}")
