# Measuring the loop

`python -m auto_mate.evals` answers one question with numbers instead of opinions: **how often does an approach get a
task right, and what does that cost in tokens and money?** It runs each task under several *arms*, grades the result
with tests the agent never saw, and prints a comparison.

It is a developer tool, not part of the test suite. Nothing in `tests/` calls a real model; this is the only code that
spends quota on purpose, and it never starts without a spending cap and a confirmation.

## The arms

| arm | what it is |
|---|---|
| `single-shot` | One Claude Code call with the same permissions as the loop's implementer: the cheapest possible attempt. |
| `retry` | Up to `--attempts` stateless calls; each later call is told how the visible checks failed. No planner, no verifier: the honest cheap competitor to a plan-and-verify loop. |
| `auto-mate` | The real loop (investigate, implement, verify, evaluate). The harness plays the human: it approves the plan, and any scope extension, as soon as the loop asks. |

Every arm gets the same task text, the same checks and a fresh repository. The loop also gets a fresh platform home, so
no earlier run's history reaches a prompt. `--model` pins every arm to one model for a like-for-like cost comparison.

## Commands

```bash
python -m auto_mate.evals validate                  # free, no model: every task is unsolved at the start and solved by its solution
python -m auto_mate.evals run --out /tmp/eval-1 --max-total-usd 10 [--arms A,B] [--tasks T,U] [--reps N] [--model M] [--yes]
python -m auto_mate.evals report /tmp/eval-1        # reprint the comparison, also while a run is still going
```

`run` appends each run to `results.jsonl` as it finishes. Run it again with the same `--out` to continue: finished runs
are skipped, and what they cost still counts against the cap. The order of the arms is shuffled per task and repetition
(seeded by `--seed`), so no arm always goes first.

## Cost and safety

- `--max-total-usd` is required. Before every run the harness checks everything spent so far plus the most one more run
  may spend (`--max-run-usd`, default $2), so the cap is not overshot, except by calls that report no cost (a timeout
  kills the CLI before it can). Those are charged at the per-run cap and left out of the cost columns.
- `cost~$` is the CLI's own estimate at API prices. On a subscription it means quota, not money.
- A corpus is code you will run: its checks execute as you and its repositories are handed to an agent. Only run
  corpora you wrote or reviewed.
- Agents run as you, as in the loop (see the main README's limitations). The hidden tests are kept out of the agent's
  repository until grading, but an agent that searched your disk could find them.

## Reading the results

- **resolved**: the hidden grader passed. **verified**: the arm thought it was done (the loop reached its approval gate;
  the plain arms' visible checks pass). **false pass**: verified, yet the grader failed.
- **per resolved run** divides all spend, failed runs included, by the runs that were resolved: the cost of getting one
  right.
- The interval is a 95% Wilson interval. With a handful of tasks it is wide, and that is the point. Compare cost only
  between arms that resolve about the same share.
- The `auto-mate` arm approves its own gates, so it measures the loop, not the value of a human gate. That needs a
  blind human review, not this tool.

## Adding a task

```
evals/corpus/<id>/
  task.yaml    id (the directory name), kind (feature|bug), description, acceptance_criteria, checks
  repo/        the starting files: all an agent ever sees, committed into a fresh git repository for each run
  hidden/      files copied over the repository after the agent finishes
  solution/    files that fix the task, used by `validate` to prove the grader can pass
```

`checks` are what an agent may run, and what the loop verifies with; the same checks with `hidden/` added are the
grader. `{python}` in a command means the interpreter running the harness. Run `validate` before using a task: it fails
a task that is already solved at the start or that its own solution does not solve.

The corpus that tells you something about your code is one you mine from your own merged fixes: the commit before a fix
is `repo/`, the tests the fix added are `hidden/`, and the fix is `solution/`.

## What the seed corpus is, and is not

The three tasks here are small Python tasks that prove the pipeline end to end and give a first comparison of overhead.
They are not a benchmark: three tasks support no claim about capability. One has a trap (the obvious shallow copy passes
the visible tests and fails the hidden ones), which is what a false pass looks like.

## Not built yet

- **An ultracode arm.** Ultracode is an interactive Claude Code mode, and its keyword does not start a workflow from
  `claude -p` (Claude Code docs), so it cannot be scripted like the other arms. Whether `claude --effort ultracode` runs
  headless, and what it would cost, is unverified: probe it with one tiny capped call before adding an arm. An
  "ultracode-style" recipe built from plain calls (best-of-n, several verifiers, a judge) is the alternative.
- Parallel runs (they are sequential, which keeps the cap exact), a container sandbox, and public benchmark adapters.
