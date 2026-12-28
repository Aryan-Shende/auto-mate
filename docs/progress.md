# Build log

## Milestone 1: Foundation (done)

- uv project, Python >=3.11, src layout, deps: pydantic, pyyaml, typer.
- `models.py` (records, agent output schemas, evaluation), `state.py` (transition table + explicit recovery),
  `errors.py` (failure classes; only implementation/verification failures are retryable).
- `config.py` + `data/default_config.yaml`: layered config with a restricted repo-file whitelist
  (`verification.checks|timeout_seconds`, `context.hints`); read-only enforcement for planner/verifier permissions.
- `home.py`: `~/.auto-mate/` with one directory per project (own DB, runtime, worktrees, config, notes).
- `store.py`: per-project SQLite (WAL, busy timeout), atomic `transition()` that validates + persists reason/timestamps.
- `locks.py`: flock-based task/git locks; a held task lock means the task has a live process.
- `redact.py`, `logs.py`, `context.py`.

Decisions made while building:
- Project history is derived from the structured `final_result` of finished tasks at prompt-build time
  instead of a separate `history.md`; there is no second file to corrupt under concurrent tasks.
- A repository-committed file cannot set evaluation gates (that would let a repo weaken its own guardrails);
  it can only declare checks, timeouts and context hints.
- A project with no required `test` check is rejected before a task starts; the platform never guesses.
- POSIX only (flock).

## Milestone 2: Claude Code integration (done)

- `executors/base.py`: engine-neutral `ExecutionRequest` / `ExecutionResult` / `Executor` contract. The orchestrator
  depends only on this; the request carries an abstract tier, never CLI flags.
- `executors/claude.py`: capability discovery from `claude --help` (isolation flags mandatory, others degrade),
  argv arrays only, prompt via stdin, new process group killed on timeout/interrupt, normalized results,
  failure classification (model rejected, auth, usage limit, budget, generic), secret redaction.
- `smoke.py`: one cheap structured call (`auto-mate smoke-test` wires to it in M5).

Verified against the real CLI 2.1.220 (subscription login, no API key):
- Isolation flags work: `--setting-sources project,local --strict-mcp-config --no-session-persistence` leave
  0 plugins, 0 MCP servers, no hooks, only built-in skills. Without them the user's 4 plugins, ~100 skills, an MCP
  server and 4 SessionStart hooks all leak into agent runs. `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` removes
  per-directory auto-memory.
- Smoke call: haiku/low, ~$0.01, ~3s. Cost fields are present on a subscription (API-equivalent estimates).
- `--permission-mode dontAsk` denies a non-allowlisted Bash command (file not created) and reports it in
  `permission_denials`; the call still "succeeds", so M3 must log denials. Allowlisted `Bash(git status *)` runs.
- Rejected model alias: `is_error: true` with `subtype: "success"` and `api_error_status: 404`; classification keys on
  `is_error`/status, not `subtype`.

## Milestones 3 and 4: Engineering workflow, verification and evaluation (done)

- `git.py`: repo validation, clean-checkout guard, worktree isolation, snapshot, task-branch-only commit, `clean`
  that never drops a branch holding committed work.
- `routing.py` (pure rules: plan complexity, escalation per failed iteration, repeated-failure jump, `max_tier`,
  verifier tier >= implementer tier), `permissions.py` (role tool lists + platform-owned deny list).
- `prompts/*.md` + `prompts.py` + `agents.py`: three role invocations sharing one runner that persists executions,
  bounds spend, and gives malformed output exactly one repair attempt.
- `verification.py`: config-only argv checks, allow-listed env, process-group kill on timeout.
- `evaluation.py`: deterministic gates + weighted score; gates can never be overridden by score; feedback names the
  failing test, file, expected/actual, and always carries the raw output tail.
- `loop.py` (pure decisions), `orchestrator.py` (lifecycle, locking, recovery, approve/reject/cancel/clean, resume),
  `reports.py`, `session.py` (per-project composition root).

Decisions made while building:
- Malformed *implementer* output (after one repair) iterates; malformed planner/verifier output stops the task as an
  agent failure, since re-running the implementer cannot fix it. This needed a legal `IMPLEMENTING -> ITERATING` edge.
- Budget enforcement is a hard remaining-budget cap passed to every call, not a per-tier cost forecast.
- Target repos must `.gitignore` build/test artifacts; anything untracked counts as a change.
- Required-check timeouts fail the task (not retried); the evidence is kept and `resume` is allowed after a fix.

Tests: 171 passing (unit + integration + the 10 acceptance scenarios against real git, SQLite and check subprocesses;
only the AI engine is faked).

## Milestone 5: CLI and reporting (done)

- `cli.py` (Typer): `init`, `doctor`, `run`, `history`, `report`, `approve`, `reject`, `cancel`, `resume`, `clean`,
  `smoke-test`, `task show|iteration`, `project list|show|remove`. Platform errors become one actionable line + exit 1.
  Task-id commands locate the owning project themselves. `approve` asks twice (approve, then commit; commit defaults to No).
- `doctor.py`: python/git/claude CLI + flags + login (account identifiers never printed), API-key env warning,
  repo and verification-config checks. `session.py` split into a side-effect-free `load_project_config` and
  `open_session`, so read-only commands never create a project.
- `reports.py` writes the spec's directory layout; `final-report.md` has every required section.

## Milestone 6: End-to-end validation (done)

- All 10 acceptance scenarios pass (`tests/test_acceptance.py`) plus 19 extra orchestrator tests and 18 CLI tests.
- **Live runs against real Claude Code 2.1.220** (3 tasks on a throwaway repo, ~$0.45 estimated spend in total):
  plan -> implement -> verify -> evaluate -> approval gate in ~55s each, scores 98-100, routing sonnet (planner) /
  haiku (low-complexity implementer, verifier >= implementer), main checkout untouched, approve + local commit +
  `clean` verified (branch kept because it holds the commit).
- Clean install: wheel contains prompts and default config; a fresh venv on Python 3.11 and 3.12 runs `init`/`doctor`.
  The full suite (192 tests) passes on 3.11 and 3.12.

Defects found by validation (all fixed, all covered by tests):
1. `typer.unstyle` does not exist (this Typer vendors click privately): every table command crashed. Local ANSI stripper.
2. Implementer was denied `python -m pytest` because only the configured absolute-path command is allowed and the
   agent could not know it. The prompt now lists the exact permitted commands.
3. New (untracked) files were invisible to `git diff` and to the report's diff stat, and to the verifier agent.
   `snapshot()` now marks intent-to-add in the task worktree only.
4. **Isolation hole:** a bare `Write`/`Read`/`Grep` allow rule reaches outside the working directory (the implementer
   wrote a file to an arbitrary absolute path). File tools are now path-scoped (`Name(./**)`); verified live that
   absolute paths, `../`, symlinks, Grep, Glob and `git diff --output=` cannot escape.
5. Duplicated process-group termination in two modules -> `procs.py`. `FailureClass.retryable` existed but the controller
   hard-coded its own policy -> controller now consults it. Removed an unused `Evaluation.gates_passed`.
6. Raw output tail is now always included in feedback (pytest truncates its short-summary assertion line).
7. Malformed planner/verifier output was mislabelled `implementation`; now `agent_execution`.

## Feature: ticket intake (`/ask-to-develop-a-feature`) and Plane (branch `feat/ticket-intake`)

- `tickets.py`, `plane.py`, `skills.py`, the packaged skill, `ticket ...` / `run --ticket` / `install-skill` commands,
  `integrations.plane` config, a read-only Plane check in `doctor`, `Task.ticket_id` + migration.
- Tests: 88 new (280 total). Plane is exercised against a local fake server (`tests/fake_plane.py`).

Verified live against Claude Code 2.1.220:
- The skill loads as `/ask-to-develop-a-feature`; its pre-approved preflight ran with zero permission denials; it read
  the repo, asked informed questions with recommendations, wrote nothing and saved no ticket (headless, ~$0.40 on sonnet).
- `ticket create` -> `run --ticket` ran plan -> implement -> verify -> evaluate to the approval gate (score 98); the code
  was then checked independently against all four criteria; the plan's criteria were identical to the ticket's.
- The migration ran on a real database created before the change.

Later verified against a self-hosted Plane instance: a read-only `doctor` check (HTTP 200), then one real `ticket publish`
of a labelled throwaway ticket, read back from Plane. The name, priority, `external_source`/`external_id` and the escaped
HTML description were stored as sent, and a second publish was refused locally. Other Plane versions are untested.

Not verified: the interactive `AskUserQuestion` path (headless sessions cannot answer it, so the skill fell back to
plain-text questions); a retry iteration against the real model.

Decisions: Plane config is platform-owned and https-only (localhost excepted); no redirects are followed; the API key
comes from an environment variable only; no tracker interface until a second tracker exists; project-scope skill
install was left out because writing `.claude/` into a target repo would dirty it and block the loop's clean-checkout rule.

## Correction: repository-level Claude config (branch `fix/agent-setting-sources`)

The M2 isolation check above used `--setting-sources project,local`. That excluded the *user's* config but opted in to the
*target repository's*: an experiment with a hostile repo showed its `.claude/settings.json` `SessionStart` hook running a
command as the user in an agent session (including the read-only roles), and its `CLAUDE.md` being obeyed as instructions.
Not widened: a project `permissions.allow` rule (the platform's policy held), and the implementer's `Write` to
`.claude/settings.json` is denied by Claude Code, so an agent cannot plant a hook for a later session. `--setting-sources ""`
stopped both effects (so did `local` or `user` alone; `disableAllHooks` alone stopped the hook but not the `CLAUDE.md`).
The flag is now `""`. Findings are repo-content effects, not model effects.

## Rename: Loop Engineering -> Auto-Mate (branch `chore/rename-auto-mate`)

Package `auto_mate`, command and distribution `auto-mate`, `AUTO_MATE_HOME`, `~/.auto-mate`, repository config file
`.auto-mate.yaml`, base exception `AutoMateError`, commit trailer `Auto-Mate-Task:`, Plane `external_source` `auto-mate`,
and new task branches `auto-mate/<id>`. The concept words stay: the `loop:` config section, `LoopController`, `loop.py`
and "engineering loop" describe the loop, not the product.

No history was rewritten and no compatibility shim was added (the public repository had no clones, forks or visitors, and
no real platform home existed). Consequences, all fail-safe and pinned by tests: the old environment variable is ignored,
a committed `.loop-engineering.yaml` is ignored (the platform then refuses to start for lack of configured checks), tasks
created before the rename keep the `loop/` branch names stored in their rows, and Plane work items created earlier keep
`external_source: loop-engineering`. The skill's pre-approved command patterns were renamed in the same change so no
pre-approval for the old command name remains.
