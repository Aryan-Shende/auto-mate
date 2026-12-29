"""python -m auto_mate.evals {validate,run,report}: measure the loop on tasks with a hidden grader."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Annotated

import typer

from auto_mate.cli import YesOpt, guarded
from auto_mate.config import Config
from auto_mate.errors import ConfigError
from auto_mate.evals.arms import ARMS, Settings
from auto_mate.evals.corpus import CorpusTask, load_corpus, validate_task
from auto_mate.evals.report import load_results, render
from auto_mate.evals.runner import run_eval
from auto_mate.executors.base import Executor
from auto_mate.executors.claude import ClaudeCodeExecutor
from auto_mate.models import Tier

app = typer.Typer(
    help="Measure the loop on tasks with a hidden grader: resolve rate against tokens and cost, for the loop and two plain baselines.",
    no_args_is_help=True,
    add_completion=False,
)
DEFAULT_CORPUS = Path("evals/corpus")
CorpusOpt = Annotated[Path, typer.Option("--corpus", help="Directory of tasks (each <task>/task.yaml).")]


def real_executor(cfg: Config) -> Executor:
    return ClaudeCodeExecutor(cfg.claude, cfg.routing)


make_executor = real_executor  # the single place an engine is chosen; tests replace it


def _refuse_inside_tests() -> None:
    """No test may spend real quota. A test that reaches the real engine has forgotten to replace ``make_executor``."""
    if make_executor is real_executor and "PYTEST_CURRENT_TEST" in os.environ:
        raise ConfigError("refusing to start real model runs from inside a test run; replace make_executor in the test")


def _select(tasks: list[CorpusTask], ids: str | None) -> list[CorpusTask]:
    if not ids:
        return tasks
    known = {t.id: t for t in tasks}
    wanted = [i.strip() for i in ids.split(",") if i.strip()]
    missing = [i for i in wanted if i not in known]
    if missing or not wanted:
        raise ConfigError(f"unknown task id(s) {missing or ids!r}; the corpus has: {', '.join(known)}")
    return [known[i] for i in wanted]


@app.command()
@guarded
def validate(corpus: CorpusOpt = DEFAULT_CORPUS) -> None:
    """Check that every task is unsolved at the start and solved by its reference solution. Free: no model is called."""
    failed = 0
    with tempfile.TemporaryDirectory() as scratch:
        for task in load_corpus(corpus):
            problems = validate_task(task, Path(scratch) / task.id)
            failed += bool(problems)
            typer.echo(("ok    " if not problems else "FAIL  ") + task.id + "".join(f"\n        {p}" for p in problems))
    raise typer.Exit(1 if failed else 0)


@app.command()
@guarded
def run(
    out: Annotated[Path, typer.Option("--out", help="Directory for the results; rerunning with the same one resumes.")],
    max_total_usd: Annotated[float, typer.Option("--max-total-usd", min=0.01, help="Hard cap on the estimated spend of the whole evaluation.")],
    corpus: CorpusOpt = DEFAULT_CORPUS,
    arms: Annotated[str, typer.Option(help="Comma-separated arms: " + ", ".join(ARMS))] = ",".join(ARMS),
    tasks: Annotated[str | None, typer.Option(help="Comma-separated task ids (default: every task).")] = None,
    reps: Annotated[int, typer.Option(min=1, help="How often every task and arm is repeated.")] = 1,
    seed: Annotated[int, typer.Option(help="Seeds the order in which the arms run.")] = 0,
    max_run_usd: Annotated[float, typer.Option(min=0.01, help="Cap on the estimated spend of one run.")] = 2.0,
    tier: Annotated[Tier, typer.Option(help="Model tier of the plain arms (the loop routes by itself).")] = Tier.STANDARD,
    model: Annotated[str | None, typer.Option(help="Pin every arm to this model for a like-for-like comparison.")] = None,
    attempts: Annotated[int, typer.Option(min=1, help="How many calls the retry arm may make.")] = 3,
    yes: YesOpt = False,
    keep: Annotated[bool, typer.Option("--keep", help="Keep every run's working directory (repository, platform home, check logs).")] = False,
) -> None:
    """Run tasks under each arm against the real Claude Code engine. This spends quota, so it never starts without a cap and a yes."""
    _refuse_inside_tests()
    chosen = [a.strip() for a in arms.split(",") if a.strip()]
    if not chosen or any(a not in ARMS for a in chosen):
        raise ConfigError(f"--arms must be a comma-separated list from: {', '.join(ARMS)}")
    selected = _select(load_corpus(corpus), tasks)
    typer.echo(
        f"{len(selected) * len(chosen) * reps} run(s): {len(selected)} task(s) x arms [{', '.join(chosen)}] x {reps} rep(s). "
        f"Estimated spend is capped at ${max_total_usd:.2f} in total and ${max_run_usd:.2f} per run (estimates at API prices; "
        f"on a subscription this uses quota). Results go to {out}."
    )
    if not yes and not typer.confirm("Start?", default=False):
        raise typer.Exit(1)
    settings = Settings(tier=tier, model=model, max_run_usd=max_run_usd, attempts=attempts)
    results = run_eval(selected, chosen, out, make_executor, reps=reps, seed=seed, max_total_usd=max_total_usd, settings=settings, keep=keep, say=typer.echo)
    typer.echo("\n" + render(results))


@app.command()
@guarded
def report(path: Annotated[Path, typer.Argument(help="A results.jsonl file, or the directory that holds it.")]) -> None:
    """Print the comparison for a finished or stopped evaluation."""
    typer.echo(render(load_results(path)))


if __name__ == "__main__":
    app()
