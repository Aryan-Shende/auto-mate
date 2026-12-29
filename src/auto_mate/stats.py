"""Token and cost accounting over recorded agent invocations. Pure: the caller loads the rows."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from auto_mate.models import AgentExecution, ModelTokens, Task, TaskStatus


@dataclass
class Tally:
    calls: int = 0
    repairs: int = 0  # the one re-ask after a malformed or unverifiable reply
    no_data: int = 0  # reported no tokens: timed out, interrupted, failed first, or recorded before tracking existed
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost_usd: float = 0.0  # the engine's own estimate at API prices
    seconds: float = 0.0

    def add(self, e: AgentExecution) -> None:
        self.calls += 1
        self.repairs += e.attempt > 1
        self.cost_usd += e.cost_usd or 0.0
        if e.completed_at:
            self.seconds += (e.completed_at - e.started_at).total_seconds()
        if e.usage is None:
            self.no_data += 1
        else:
            self.add_tokens(e.usage.total())

    def add_tokens(self, t: ModelTokens) -> None:
        self.input += t.input
        self.output += t.output
        self.cache_read += t.cache_read
        self.cache_write += t.cache_write


@dataclass
class Stats:
    tasks: int = 0
    approved: int = 0  # a human accepted the result
    failed: int = 0
    total: Tally = field(default_factory=Tally)
    by_role: dict[str, Tally] = field(default_factory=dict)
    by_model: dict[str, Tally] = field(default_factory=dict)


def summarize(tasks: Iterable[Task], executions: Iterable[AgentExecution]) -> Stats:
    s = Stats()
    for t in tasks:
        s.tasks += 1
        s.approved += t.status is TaskStatus.COMPLETED
        s.failed += t.status is TaskStatus.FAILED
    for e in executions:
        s.total.add(e)
        s.by_role.setdefault(e.agent_role.value, Tally()).add(e)
        if e.usage:
            for name, m in e.usage.models.items():
                tally = s.by_model.setdefault(name, Tally())
                tally.add_tokens(m)
                tally.cost_usd += m.cost_usd or 0.0
    return s


def compact(n: float) -> str:
    """A token count for people: exact below 10,000, then 12.3K or 1.23M."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    return f"{n / 1000:.1f}K" if n >= 10_000 else f"{n:.0f}"


def clock(seconds: float) -> str:
    minutes, secs = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m{secs:02d}s" if minutes else f"{secs}s"
