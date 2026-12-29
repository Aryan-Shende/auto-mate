"""python -m auto_mate.evals {validate,run,report}: measure the loop on tasks with a hidden grader."""

from __future__ import annotations

import os
import re
import shlex
import tempfile
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

import typer
import yaml

from auto_mate.cli import YesOpt, guarded
from auto_mate.config import Config, build_config, default_config_yaml
from auto_mate.errors import ConfigError
from auto_mate.evals.arms import ARMS, DEFAULT_ARMS, Settings
from auto_mate.evals.normal import NormalSessionExecutor
from auto_mate.evals.corpus import CorpusTask, load_corpus, mine_task, validate_task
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


def real_normal_executor(cfg: Config) -> Executor:
    return NormalSessionExecutor(cfg.claude, cfg.routing)


make_executor = real_executor  # the single place an engine is chosen; tests replace it
make_normal_executor = real_normal_executor  # likewise, for the opt-in "normal" arm


def _refuse_inside_tests(arms: list[str]) -> None:
    """No test may spend real quota. A test that reaches a real engine has forgotten to replace ``make_executor``."""
    real = make_executor is real_executor or ("normal" in arms and make_normal_executor is real_normal_executor)
    if real and "PYTEST_CURRENT_TEST" in os.environ:
        raise ConfigError("refusing to start real model runs from inside a test run; replace make_executor in the test")


def _read_overrides(path: Path | None) -> dict[str, Any]:
    """The --loop-config file, checked against the real config schema before any call is made."""
    if path is None:
        return {}
    try:
        data = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"--loop-config {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"--loop-config {path}: the top level must be a mapping")
    build_config(yaml.safe_load(default_config_yaml()), data)  # raises on an unknown key or a bad value, naming it
    return data


class Kind(StrEnum):
    BUG = "bug"
    FEATURE = "feature"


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
def mine(
    repo: Annotated[Path, typer.Option("--repo", help="A git repository that contains the fix.")],
    fix: Annotated[str, typer.Option("--fix", help="The commit that fixed it; its first parent is the starting point.")],
    task_id: Annotated[str, typer.Option("--id", help="The task's id, which is also its directory name.")],
    check: Annotated[list[str], typer.Option("--check", help='A command that runs the tests, e.g. "python -m pytest -q tests/test_x.py". Repeatable.')],
    corpus: CorpusOpt = DEFAULT_CORPUS,
    kind: Annotated[Kind, typer.Option(help="What the fix was.")] = Kind.BUG,
) -> None:
    """Make a task from a commit that fixed something. The tests it added or changed become the hidden grader and the rest of
    the change the reference solution; you write the description, then run `validate`. Keep a corpus of your own code private."""
    mined = mine_task(repo, fix, corpus / task_id, task_id, kind.value, [shlex.split(c) for c in check])
    typer.echo(f"Wrote {corpus / task_id}: {len(mined.hidden)} hidden test file(s), {len(mined.solution)} solution file(s).")
    for note in mined.skipped:
        typer.echo(f"  not carried over: {note}")
    for warning in mined.warnings:
        typer.secho(f"  warning: {warning}", fg=typer.colors.YELLOW)
    typer.echo(f"Next: replace the placeholder description (and add acceptance criteria) in {corpus / task_id / 'task.yaml'}, then run `validate`.")


@app.command()
@guarded
def run(
    out: Annotated[Path, typer.Option("--out", help="Directory for the results; rerunning with the same one resumes.")],
    max_total_usd: Annotated[float, typer.Option("--max-total-usd", min=0.01, help="Hard cap on the estimated spend of the whole evaluation.")],
    corpus: CorpusOpt = DEFAULT_CORPUS,
    arms: Annotated[str, typer.Option(help="Comma-separated arms: " + ", ".join(ARMS) + ". `normal` runs the repository's own hooks and CLAUDE.md, as the CLI does by default, so it is opt-in.")] = ",".join(DEFAULT_ARMS),
    tasks: Annotated[str | None, typer.Option(help="Comma-separated task ids (default: every task).")] = None,
    reps: Annotated[int, typer.Option(min=1, help="How often every task and arm is repeated.")] = 1,
    seed: Annotated[int, typer.Option(help="Seeds the order in which the arms run.")] = 0,
    max_run_usd: Annotated[float, typer.Option(min=0.01, help="Cap on the estimated spend of one run.")] = 2.0,
    tier: Annotated[Tier, typer.Option(help="Model tier of the plain arms (the loop routes by itself).")] = Tier.STANDARD,
    model: Annotated[str | None, typer.Option(help="Pin every arm to this model for a like-for-like comparison.")] = None,
    attempts: Annotated[int, typer.Option(min=1, help="How many calls the retry arm may make.")] = 3,
    yes: YesOpt = False,
    keep: Annotated[bool, typer.Option("--keep", help="Keep every run's working directory (repository, platform home, check logs).")] = False,
    loop_config: Annotated[Path | None, typer.Option("--loop-config", help="YAML overrides for the loop's platform config, for example one tier's effort. The spending caps always win. Only the auto-mate arm uses it.")] = None,
    label: Annotated[str | None, typer.Option(help="Names this variant of the loop arm in the results (default: the --loop-config file's name).")] = None,
) -> None:
    """Run tasks under each arm against the real Claude Code engine. This spends quota, so it never starts without a cap and a yes."""
    chosen = [a.strip() for a in arms.split(",") if a.strip()]
    if not chosen or any(a not in ARMS for a in chosen):
        raise ConfigError(f"--arms must be a comma-separated list from: {', '.join(ARMS)}")
    _refuse_inside_tests(chosen)
    selected = _select(load_corpus(corpus), tasks)
    overrides = _read_overrides(loop_config)
    name = label or (loop_config.stem if loop_config else None)
    if name is not None and not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", name):
        raise ConfigError("--label may use letters, digits, '.', '_' and '-' (up to 40 characters)")
    typer.echo(
        f"{len(selected) * len(chosen) * reps} run(s): {len(selected)} task(s) x arms [{', '.join(chosen)}] x {reps} rep(s). "
        f"Estimated spend is capped at ${max_total_usd:.2f} in total and ${max_run_usd:.2f} per run (estimates at API prices; "
        f"on a subscription this uses quota). Results go to {out}."
    )
    if "normal" in chosen:
        typer.secho("The normal arm runs the repository's own hooks and CLAUDE.md, as the CLI does by default: only use it on a corpus you trust.", fg=typer.colors.YELLOW)
    if overrides:
        typer.echo(f"The auto-mate arm runs as '{name}' with these config overrides (the spending caps still apply):\n{yaml.safe_dump(overrides).rstrip()}")
    if not yes and not typer.confirm("Start?", default=False):
        raise typer.Exit(1)
    settings = Settings(tier=tier, model=model, max_run_usd=max_run_usd, attempts=attempts, loop_config=overrides, label=name)
    results = run_eval(selected, chosen, out, make_executor, reps=reps, seed=seed, max_total_usd=max_total_usd, settings=settings, keep=keep, say=typer.echo, make_normal_executor=make_normal_executor)
    typer.echo("\n" + render(results))


@app.command()
@guarded
def report(path: Annotated[Path, typer.Argument(help="A results.jsonl file, or the directory that holds it.")]) -> None:
    """Print the comparison for a finished or stopped evaluation."""
    typer.echo(render(load_results(path)))


if __name__ == "__main__":
    app()
