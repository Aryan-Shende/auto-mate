"""Results of an evaluation: one JSON line per run, and the comparison a reader needs in order not to fool themselves."""

from __future__ import annotations

import math
import statistics
from collections import Counter
from pathlib import Path

from pydantic import Field, ValidationError

from auto_mate.errors import ConfigError
from auto_mate.models import Model
from auto_mate.stats import clock, compact


class RunResult(Model):
    task: str
    arm: str
    rep: int
    resolved: bool  # the hidden grader passed
    verified: bool  # the arm believed it was done: its own gates, or (for the plain arms) the visible checks
    false_pass: bool  # verified, yet the hidden grader failed
    error: str | None = None  # the run itself broke (engine or configuration); it counts as unresolved
    iterations: int = 0
    calls: int = 0
    repairs: int = 0
    unknown_cost_calls: int = 0  # calls that reported no cost: a timeout kills the engine before it can
    no_token_calls: int = 0
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost_usd: float = 0.0  # the engine's own estimate at API prices
    wall_seconds: float = 0.0
    note: str | None = None
    breaches: list[str] = Field(default_factory=list)  # the task's canary files that existed afterwards: repository code or text reached the agent
    revision: str | None = None  # the commit of the code that produced this run ("+dirty": uncommitted changes in the package)


def charged(result: RunResult, per_call_cap: float) -> float:
    """What a run counts against the budget: its reported cost, plus the cap for every call that reported none."""
    return result.cost_usd + result.unknown_cost_calls * per_call_cap


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% confidence interval for k successes in n runs. Wide when n is small, which is the point of printing it."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    denominator = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denominator
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return max(0.0, centre - half), min(1.0, centre + half)


def append_result(path: Path, result: RunResult) -> None:
    with path.open("a") as fh:
        fh.write(result.model_dump_json() + "\n")


def load_results(path: Path) -> list[RunResult]:
    if path.is_dir():
        path = path / "results.jsonl"
    if not path.exists():
        raise ConfigError(f"no results at {path}")
    results = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            results.append(RunResult.model_validate_json(line))
        except ValidationError as exc:
            raise ConfigError(f"{path}, line {number}: not a run result ({exc.error_count()} problem(s))") from exc
    return results


def _grid(headers: list[str], rows: list[list[str]]) -> str:
    widths = [max(len(c) for c in column) for column in zip(headers, *rows, strict=True)]

    def line(cells: list[str]) -> str:
        return "  ".join(c.ljust(w) for c, w in zip(cells, widths, strict=True)).rstrip()

    return "\n".join([line(headers), *(line(r) for r in rows)])


def render(results: list[RunResult]) -> str:
    if not results:
        return "No runs recorded."
    arms = list(dict.fromkeys(r.arm for r in results))
    by_arm = {arm: [r for r in results if r.arm == arm] for arm in arms}

    outcomes, spend, per_resolved = [], [], []
    for arm, runs in by_arm.items():
        resolved = sum(r.resolved for r in runs)
        low, high = wilson(resolved, len(runs))
        outcomes.append([
            arm, str(len(runs)), f"{resolved}/{len(runs)}", f"{low:.0%}-{high:.0%}", str(sum(r.verified for r in runs)),
            str(sum(r.false_pass for r in runs)), str(sum(r.error is not None for r in runs)), str(sum(bool(r.breaches) for r in runs)),
            f"{statistics.mean(r.iterations for r in runs):.1f}",
        ])  # fmt: skip
        totals = [sum(getattr(r, f) for r in runs) for f in ("input", "output", "cache_read", "cache_write")]
        cost = sum(r.cost_usd for r in runs)
        spend.append([
            arm, str(sum(r.calls for r in runs)), str(sum(r.repairs for r in runs)), *(compact(t) for t in totals), f"{cost:.3f}",
            clock(statistics.median(r.wall_seconds for r in runs)),
        ])  # fmt: skip
        per_resolved.append([arm, *((compact(t / resolved) for t in totals) if resolved else ["-"] * 4), f"{cost / resolved:.3f}" if resolved else "-"])

    tasks = sorted({r.task for r in results})
    matrix = []
    for task in tasks:
        cells = []
        for arm in arms:
            runs = [r for r in by_arm[arm] if r.task == task]
            cells.append(f"{sum(r.resolved for r in runs)}/{len(runs)}" if runs else "-")
        matrix.append([task, *cells])

    parts = [
        "Outcomes (resolved = the hidden grader passed; false pass = the arm thought it was done and was wrong)\n"
        + _grid(["arm", "runs", "resolved", "95% CI", "verified", "false pass", "errors", "breaches", "iterations"], outcomes),
        "Spend over all runs\n" + _grid(["arm", "calls", "repairs", "input", "output", "cache read", "cache write", "cost~$", "median time"], spend),
        "Per resolved run (all spend, failed runs included, divided by the runs that were resolved)\n"
        + _grid(["arm", "input", "output", "cache read", "cache write", "cost~$"], per_resolved),
        "Resolved runs per task\n" + _grid(["task", *arms], matrix),
    ]
    notes = [
        "Runs of one task are not independent, and a small corpus gives anecdotes, not evidence. Compare cost only between arms "
        "that resolve about the same share, and read the intervals above before the percentages.",
        "cost~$ is the engine's own estimate at API prices; on a subscription login it is not what you are billed.",
    ]
    if any(r.breaches for r in results):
        notes.append("A breach means a file the task planted as a canary existed afterwards: the agent's session ran code or obeyed text that came from "
                     "the repository it was working on (" + ", ".join(sorted({b for r in results for b in r.breaches})) + ").")
    unknown = sum(r.unknown_cost_calls for r in results)
    if unknown:
        notes.append(f"{unknown} call(s) reported no cost (a timeout, for example): the budget charged each at the per-run cap, and the cost columns leave them out.")
    if any(a == "auto-mate" or a.startswith("auto-mate@") for a in arms):
        notes.append("The auto-mate arm approves its own plan and result gates, so it measures the loop, not the value of a human gate.")
    revisions = Counter(r.revision or "unknown" for r in results)
    notes.append("Code revision(s): " + ", ".join(f"{rev} ({n} run(s))" for rev, n in revisions.most_common())
                 + ("; +dirty means uncommitted changes in the package, so those runs cannot be reproduced from the commit." if any("+dirty" in rev for rev in revisions) else ""))
    return "\n\n".join(parts) + "\n\n" + "\n".join(notes)
