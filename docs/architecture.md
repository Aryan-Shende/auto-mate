# Architecture (Stage A)

Stage A is a **reliable single-loop engineering platform**. The design goal is that Stage B (multi-agent)
is an extension of the seams below, not a rewrite. It is not yet a multi-agent platform, and the code
does not pretend otherwise: planner, implementer and verifier are sequential invocations of one engine
with different prompts and permissions.

## Components

```
cli.py ──────────────► orchestrator.py ──► loop.py (pure decisions)
 (thin: prompts, output)   │  lifecycle, persistence,
                           │  locks, recovery, approval
        ┌──────────────────┼───────────────────────────────┐
        ▼                  ▼                               ▼
   agents.py          verification.py                 evaluation.py
   Planner/Implementer/    config-only argv checks,        deterministic gates + scores,
   Verifier + AgentRunner  allow-listed env, timeouts      structured feedback
        │                                                  
        ▼                                                  routing.py (pure: tier/effort policy)
   executors/base.py  ◄── the ONLY engine contract         permissions.py (role -> scoped tool rules)
        │
        └─ executors/claude.py   Claude Code CLI adapter (flags discovered from --help)

store.py (per-project SQLite) · state.py (transition table) · git.py (worktrees, snapshot, local commit)
reports.py · home.py/session.py (per-project layout + config layering) · config.py · models.py · redact.py · locks.py
```

| Module | Responsibility | Why it exists |
| --- | --- | --- |
| `orchestrator.py` | Whole lifecycle; no engine-specific logic | Single owner of state changes, locks, recovery, approval |
| `loop.py` | After evaluation/error: await approval, iterate, or stop | Pure and unit-testable; the only retry policy |
| `agents.py` | One role invocation: persist row, bound spend, parse, one repair | Three roles share it, so there is no duplicated invocation logic |
| `executors/base.py` | `ExecutionRequest` -> `ExecutionResult` | The seam for other engines; requests carry an abstract tier, never CLI flags |
| `executors/claude.py` | Flags, env, timeouts, normalisation, failure classification | All Claude-specific knowledge lives here |
| `routing.py` | tier/effort decision | Pure rules; the policy a Stage B router can wrap |
| `permissions.py` | Config tool names -> scoped permission rules + deny list | Isolation depends on the *form* of the rule (see below) |
| `verification.py` / `evaluation.py` | Run checks / score + gate + feedback | Deterministic results stay separate from AI judgement |
| `store.py` + `state.py` | Persistence; legal transitions | `transition()` validates and persists atomically |
| `git.py` | Worktree isolation and inspection | Never touches the user's checkout |
| `tickets.py` | Validated ticket model, per-project file store, derived status | The only way a human interview enters the loop; criteria it carries are binding |
| `plane.py` | Plane work-item client (stdlib `urllib`) and idempotent `publish` | The one outward-facing integration; deliberately not behind an interface until a second tracker exists |
| `skills.py` + `skills/*/SKILL.md` | Packaged Claude Code slash command and its installer | The interview is a conversation, so it lives in the user's own session, not in a stateless agent call |

## State machine

```
CREATED -> PLANNING -> IMPLEMENTING -> VERIFYING -> EVALUATING -> AWAITING_APPROVAL -> COMPLETED
                           ^   |                       |
                           |   +--> ITERATING <--------+        any active state -> FAILED | CANCELLED
                           +--------+
```

`IMPLEMENTING -> ITERATING` exists for one case: the implementer's reply was malformed even after its single
repair attempt, so there is nothing to verify. Terminal states cannot re-enter active execution except through
the explicit `resume` recovery, which is only legal from `FAILED` into an active phase. Every transition is
persisted with a timestamp and reason in the `transitions` table.

## Failure classes and retries

`implementation`/`verification` are the only retryable classes and only the implementer acts on feedback.
`agent_execution`, `timeout`, `configuration`, `usage_limit`, `user_cancellation`, `interrupted` and `internal`
stop the task. Malformed planner/verifier output stops as `agent_execution`. `FailureClass.retryable` is the single
definition of this policy and `LoopController` is its only consumer. A usage-limit stop and a required-check timeout
are resumable; exhausting the iteration budget is not.

## Isolation (the part that matters most)

1. Work happens in `git worktree add -b loop/<id> <path> <HEAD sha>`. A dirty checkout, non-git path, or repo
   without commits is refused. The user's branch and files are never modified.
2. Commits happen only on explicit approval, only on the task branch (`commit_all` refuses the main checkout
   and any other branch). There is no code path that merges, pushes or deploys.
3. Agent permissions: `--permission-mode dontAsk`, an explicit allow-list, and a platform-owned deny list.
   **File rules must be path-scoped.** Live tests against Claude Code 2.1.220 showed that a bare `Write`, `Read`,
   `Grep` or `Glob` rule reaches outside the working directory, whereas `Name(./**)` blocks absolute paths,
   `../`, and symlink escapes. `permissions.py` generates the scoped form from friendly config names;
   `tests/test_agents.py::test_file_tools_are_scoped_to_the_worktree_never_bare` pins it. `git diff --output=PATH`
   is a write primitive inside an allowed read-only command, so it is denied explicitly.
4. Isolation flags on every call: `--no-session-persistence --setting-sources "" --strict-mcp-config`
   plus `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`; the child env has `ANTHROPIC_API_KEY`/`AUTH_TOKEN` and secret-looking
   variables removed. Without those flags, a user's global hooks, plugins and MCP servers load into agent runs, and
   with `project` among the sources the *target repository's* `.claude/settings.json` hooks would run commands as the
   user and its `CLAUDE.md` would be obeyed as instructions, in every role, before any approval. These flags are the
   same for every role, tier, model and effort (pinned by a test). Repo-controlled text reaches agents only as fenced data.
5. Verification commands come from config only, run as argv in an allow-listed environment. The repo-committed
   config is read from `HEAD`, so neither an agent nor uncommitted edits can change what "passing" means, and it
   can only set verification keys.

## Tickets: from conversation to loop

```
/ask-to-develop-a-feature  (user's interactive Claude Code session: interview, draft, human confirmation)
        │  JSON on stdin
        ▼
loop-engineering ticket create  ── validates (TicketDraft) ──► projects/<slug>/tickets/<id>.json
        │                                                          │ optional, human-confirmed
        │                                                          ▼
        │                                                   ticket publish ──► Plane work item
        ▼
loop-engineering run --ticket <id>  ──►  Task(ticket_id, description, binding criteria)  ──►  the loop (unchanged)
```

The orchestrator stays ticket-agnostic: the CLI loads the ticket and passes description, criteria and the link;
`Task.ticket_id` is the only addition to the loop's data model (added to existing databases by an additive,
idempotent migration). A ticket's status is derived from its tasks, never stored.

Trust boundaries: the skill is manual-only (`disable-model-invocation`), cannot edit files, and pre-approves only
local commands; `run` and `publish --yes` keep Claude Code's own permission prompt in addition to the skill's
explicit question. Ticket text reaches the loop's prompts inside the same fenced untrusted-data markers as any
other task text. `integrations.*` is platform-owned config, rejected from repository files.

## Concurrency and recovery

- Each task holds an `flock` for its lifetime. "Task has a live process" means "its lock is held", which the OS
  releases on any death, so there are no stale PID files. Active-state tasks with a free lock are marked
  `FAILED (interrupted)` on the next command; nothing is ever restarted automatically.
- `resume` inspects the worktree and the last executions first, shows them to the human, and only then re-enters
  the interrupted phase, telling the implementer that partial changes may exist.
- Concurrent tasks (even in one project) get separate worktrees/branches. Worktree add/remove is serialised by a
  per-project lock; the per-project SQLite DB runs in WAL mode with a busy timeout.

## Extension points for later stages

These are deliberately the *only* seams; nothing speculative was built.

| Stage | Seam already in place | What to add |
| --- | --- | --- |
| B: orchestrator/worker/judge agents | `Executor` contract; per-role `ExecutionRequest` (tools, tier, schema); `AgentRunner` | A second `Executor` implementation if wanted; wrap `routing.py` with an AI router that is *bounded by* its rules (`max_tier`, budget); a judge as another `ReviewReport` source, with explicit disagreement handling in `evaluation.py` |
| B: plan steps as subtasks | `Plan.steps` already carry files + complexity | A `subtasks` table and per-step invocations; `route_implementer` already accepts a plan, so a per-step caller is a small change |
| C: parallel workers | `git.create_worktree`, per-task locks, per-project git lock, `max_concurrent_tasks` | Per-worker branches off an integration branch, `git merge-tree` conflict detection, dependency ordering. Never share a worktree |
| D: advanced evaluation | `Evaluation.score_sources` separates deterministic from AI; `evaluate()` is pure | Benchmark datasets under `projects/<slug>/`, security-check kinds, score history from `FinalResult` |
| E: integrations | Plane publish exists (`plane.py`, human-confirmed, idempotent via `external_id`); one choke point for state changes: `Store.transition()` | Extract a tracker interface when a *second* tracker is needed; sync status back from `Store.transition()`; the approval step is already a distinct, human-owned operation |
| F: dashboard | Everything is in SQLite + JSON files with stable schemas (`models.py`) | A read-only viewer over the same files; no server needed in the platform |

## Verified facts about Claude Code 2.1.220 that the design relies on

- `--json-schema` yields `structured_output`; the Pydantic schemas (with `$defs`, `minItems`) are accepted.
- Failures are reported as `is_error: true`, sometimes with `subtype: "success"` (an invalid model gave
  `api_error_status: 404`), so classification keys on `is_error`/status, not `subtype`.
- `total_cost_usd` is present on a subscription login but is an API-equivalent estimate.
- `permission_denials` lists blocked calls while the run still "succeeds"; the platform logs them.
- Prompts go via stdin so they never appear in `ps`.
