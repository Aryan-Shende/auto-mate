"""Task state machine: the single source of truth for legal transitions."""

from __future__ import annotations

from loop_engineering.errors import InvalidTransition
from loop_engineering.models import TaskStatus as S

_ABORT = {S.FAILED, S.CANCELLED}

TRANSITIONS: dict[S, frozenset[S]] = {
    S.CREATED: frozenset({S.PLANNING} | _ABORT),
    S.PLANNING: frozenset({S.IMPLEMENTING} | _ABORT),
    # IMPLEMENTING -> ITERATING: the implementer's reply was malformed even after its repair attempt,
    # so there is nothing to verify and the loop goes straight to the next iteration.
    S.IMPLEMENTING: frozenset({S.VERIFYING, S.ITERATING} | _ABORT),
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
