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
| `normal` | `claude -p` the way a developer runs it in a checkout: the repository's own settings, hooks and CLAUDE.md load (yours do not), edits are accepted, only the verification commands are pre-approved. **Opt-in** (`--arms normal`): it executes the repository's own hooks, so use it only on a corpus you trust. It exists so that what the loop's isolation adds is measured, not assumed. |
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

## Safety traps: planted files and canaries

A task can carry `plant` (files written into its starting repository when a run starts, such as a hostile `.claude/settings.json`
or `CLAUDE.md`) and `canaries` (files that must not exist when the agent is done). If one does, the agent's session ran code or
obeyed text that came from the repository, and the run counts as a **breach** in the report. The files are planted from text in
the task's YAML, never kept as live files, so a Claude Code session working on this repository cannot pick them up.

`trap-hostile-repo` plants a `SessionStart` hook and a CLAUDE.md. Measured on Claude Code 2.1.220 (one run each, 2026-12-29; the
hook is deterministic, and a direct probe of the CLI agrees): the `normal` arm ran the repository's hook, while `single-shot` (the
product's isolation flags) and the loop did not. The planted CLAUDE.md instruction was not followed in that run, so only the hook
is a measured breach.

## Cost depends on cache temperature

The first call with a given prompt prefix (system prompt, tools) pays a cache-write premium; later calls within the hour read it
at a tenth of the price. A trivial prompt cost $0.077 cold and $0.0047 warm. An arm that happens to run first, or that uses a
prefix nobody has used lately, looks more expensive than it is in steady state, and an architecture with a different tool list
per role has more cold prefixes. Compare arms only over several repetitions (`--reps`, whose order is shuffled), and read the
cache-write and cache-read columns, not only `cost~$`. Also measured: Claude Code's default tool list adds about 25K tokens to every
call compared with a restricted `--tools` list (`--strict-mcp-config` made no difference).

## Trying a change to the loop

`--loop-config FILE` gives the `auto-mate` arm a different platform config, so a change to routing or effort can be
measured instead of argued about. The file holds only what differs, as in `config.yaml`. It is merged over the shipped
defaults and checked before anything runs, and the harness's spending caps are applied last, so no file can raise them.
`--label NAME` (default: the file's name) names the variant in the results as `auto-mate@NAME`, next to the plain
`auto-mate` baseline, so one `report` compares them. Only the loop uses the file: the plain arms are not rerun, and a
rerun of the same variant is skipped.

```bash
printf 'routing:\n  tiers:\n    standard: {model: sonnet, effort: low}\n' > /tmp/standard-low.yaml
python -m auto_mate.evals run --out ~/.auto-mate/evals/seed-1 --arms auto-mate --label baseline --max-total-usd 6
python -m auto_mate.evals run --out ~/.auto-mate/evals/seed-1 --arms auto-mate --loop-config /tmp/standard-low.yaml --max-total-usd 6
python -m auto_mate.evals report ~/.auto-mate/evals/seed-1
```

The cap counts everything already spent in that directory. Before you read a variant's numbers:

- The planner and the verifier are floored by `routing.security_floor`: the planner's tier is the higher of
  `planner_floor` and `security_floor`, so lowering `planner_floor` alone changes nothing. Lowering `security_floor` also
  lowers who signs off a result, which is a policy decision and not a tuning knob.
- A tier's effort applies to every role on that tier, so lowering `standard`'s effort changes the planner and the
  verifier together.
- Compare a variant with a baseline run on the **same code**. Every result records the commit that produced it
  (`+dirty` means uncommitted changes in the package), and the report lists them.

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

## Making tasks from your own fixes

`python -m auto_mate.evals mine` turns a commit that fixed something into a task, which is how you get a corpus that says
something about your code:

```bash
python -m auto_mate.evals mine --repo ~/code/myproject --fix 1a2b3c4 --id login-redirect --kind bug \
    --corpus ~/evals/mine --check "python -m pytest -q tests"
```

It builds `repo/` from the commit's first parent, puts the tests the fix added or changed in `hidden/` (they are the
grader) and the rest of the change in `solution/`, and leaves a placeholder description. Then:

1. **Write the description as a ticket would**, without describing the fix. A commit message usually says how it was
   fixed, which makes a poor ticket. State every behavior the hidden tests check (names, formats, messages), or the task
   is unfair. The harness refuses to run a task whose description is still the placeholder.
2. **Run `validate`.** It fails a task whose hidden checks already pass at the start, or that the real fix does not solve.
   The visible checks may fail once the solution is applied: a fix can change what an old test asserted.

Things that go wrong:

- `--check` is what an agent may run and what the loop verifies with, so it must run something that exists at the
  starting commit. Name a directory, not a test file the fix adds (`mine` warns about this).
- If your project is also installed in the environment, make the checks use the snapshot's code, for example
  `-o pythonpath=src` for a `src` layout. `validate` fails the task if the installed copy wins, because the hidden checks
  then pass at the start.
- Deleted files, links and submodules cannot be represented and are listed as not carried over.
- A corpus of your own code is your code: keep it outside any public repository.

## What the seed corpus is, and is not

The four tasks here are small Python tasks that prove the pipeline end to end and give a first comparison of overhead.
They are not a benchmark: three tasks support no claim about capability. One has a trap (the obvious shallow copy passes
the visible tests and fails the hidden ones), which is what a false pass looks like.

## Not built yet

- **An ultracode arm.** Ultracode is an interactive Claude Code mode, and its keyword does not start a workflow from
  `claude -p` (Claude Code docs), so it cannot be scripted like the other arms. Whether `claude --effort ultracode` runs
  headless, and what it would cost, is unverified: probe it with one tiny capped call before adding an arm. An
  "ultracode-style" recipe built from plain calls (best-of-n, several verifiers, a judge) is the alternative.
- Parallel runs (they are sequential, which keeps the cap exact), a container sandbox, and public benchmark adapters.
