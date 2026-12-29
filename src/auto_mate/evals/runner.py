"""Run tasks under each arm in a random order per task, with a hard cap on estimated spend, recording each run as it ends."""

from __future__ import annotations

import dataclasses
import json
import random
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from auto_mate import git
from auto_mate.errors import AutoMateError, ConfigError, GitError
from auto_mate.evals.arms import Attempt, Context, ExecutorFactory, Settings, run_arm
from auto_mate.evals.corpus import CorpusTask, Grade, grade, materialize
from auto_mate.evals.report import RunResult, append_result, charged, load_results
from auto_mate.redact import redact
from auto_mate.stats import summarize


def revision(package: Path | None = None) -> str | None:
    """The commit of the code under test, so a result says what produced it; None outside a git checkout."""
    here = package or Path(__file__).resolve().parent
    try:
        sha = git.git(["rev-parse", "--short", "HEAD"], here, check=False).strip()
        dirty = git.git(["status", "--porcelain", "--", "."], here, check=False).strip()
    except GitError:
        return None
    return f"{sha}{'+dirty' if dirty else ''}" if sha else None


def _run_one(
    task: CorpusTask, arm: str, name: str, rep: int, out: Path, make_executor: ExecutorFactory, settings: Settings, keep: bool, code: str | None,
    make_normal_executor: ExecutorFactory | None = None,
) -> RunResult:  # fmt: skip
    scratch = out / "work" / f"{task.id}.{name}.{rep}"
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    ctx = Context(task, scratch / "repo", scratch, make_executor, settings, make_normal_executor=make_normal_executor)
    started = time.monotonic()
    attempt: Attempt | None = None
    graded: Grade | None = None
    error: str | None = None
    try:
        materialize(task, ctx.workdir)
        attempt = run_arm(arm, ctx)
        graded = grade(task, attempt.workdir, scratch / "grade")
    except (AutoMateError, OSError) as exc:  # one broken run must not end the evaluation; what it spent is still counted below
        error = redact(str(exc))[:500]
    finally:
        if not keep:
            shutil.rmtree(scratch, ignore_errors=True)
    total = summarize([], ctx.calls).total
    resolved = graded.resolved if graded else False
    if attempt is not None and attempt.verified is not None:
        verified = attempt.verified
    else:
        verified = graded.visible_ok if graded else False
    notes = [attempt.note if attempt else None, graded.tail.strip()[-600:] if graded and not graded.resolved else None]
    return RunResult(
        task=task.id, arm=name, rep=rep, resolved=resolved, verified=verified, false_pass=verified and not resolved, error=error,
        iterations=attempt.iterations if attempt else 0, calls=total.calls, repairs=total.repairs,
        unknown_cost_calls=sum(1 for c in ctx.calls if c.cost_usd is None), no_token_calls=total.no_data,
        input=total.input, output=total.output, cache_read=total.cache_read, cache_write=total.cache_write,
        cost_usd=total.cost_usd, wall_seconds=time.monotonic() - started, note=" | ".join(n for n in notes if n)[:900] or None,
        breaches=list(graded.breaches) if graded else [], revision=code,
    )  # fmt: skip


def run_eval(
    tasks: list[CorpusTask], arms: list[str], out: Path, make_executor: ExecutorFactory, *, reps: int, seed: int,
    max_total_usd: float, settings: Settings, keep: bool = False, say: Callable[[str], None] = print, make_normal_executor: ExecutorFactory | None = None,
) -> list[RunResult]:  # fmt: skip
    """Runs are appended to ``out/results.jsonl`` as they finish, so a stopped evaluation keeps what it measured and a
    rerun with the same ``out`` skips what is already there. The cap is checked before every run against everything
    spent so far plus the most one more run may spend, so it cannot be overshot except by calls that reported no cost,
    which are charged at the per-run cap."""
    if settings.max_run_usd > max_total_usd:
        raise ConfigError("--max-run-usd cannot be larger than --max-total-usd")
    out.mkdir(parents=True, exist_ok=True)
    results_path = out / "results.jsonl"
    meta = out / "meta.json"
    if not meta.exists():
        meta.write_text(json.dumps({"arms": arms, "tasks": [t.id for t in tasks], "reps": reps, "seed": seed, "max_total_usd": max_total_usd, "settings": dataclasses.asdict(settings)}, indent=2))
    existing = load_results(results_path) if results_path.exists() else []
    done = {(r.task, r.arm, r.rep) for r in existing}
    spent = sum(charged(r, settings.max_run_usd) for r in existing)
    code = revision()
    for rep in range(reps):
        for task in tasks:
            order = list(arms)
            random.Random(f"{seed}:{task.id}:{rep}").shuffle(order)  # no arm always goes first, so none always meets a rate limit first
            for arm in order:
                name = f"{arm}@{settings.label}" if settings.label and arm == "auto-mate" else arm  # only the loop has variants
                if (task.id, name, rep) in done:
                    continue
                if spent + settings.max_run_usd > max_total_usd:
                    say(f"stopping: one more run could take the estimated spend past ${max_total_usd:.2f} (spent ${spent:.2f})")
                    return load_results(results_path)
                result = _run_one(task, arm, name, rep, out, make_executor, settings, keep, code, make_normal_executor)
                append_result(results_path, result)
                spent += charged(result, settings.max_run_usd)
                say(f"{task.id} / {name} / rep {rep}: {'resolved' if result.resolved else 'NOT resolved'}, cost~${result.cost_usd:.3f} (total charged ${spent:.2f} of ${max_total_usd:.2f})")
    return load_results(results_path)
