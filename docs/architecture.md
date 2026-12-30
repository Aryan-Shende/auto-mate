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
| `investigation.py` | Verifies every evidence citation against the base commit, compares changed files with the approved scope, hashes the report | The planner's output is checked mechanically, never trusted; the hash is what a human's approval binds to |
| `textsafe.py` | Strips terminal escapes, `\r` and bidi controls from untrusted text | Reports and CLI output cannot be forged by agent, repo or test output |
| `tickets.py` | Validated ticket model, per-project file store (including evidence images), derived status | The only way a human interview enters the loop; criteria it carries are binding; an image is accepted only if its content is one |
| `stats.py` | Totals of recorded tokens and cost per role and model, repairs, calls that reported nothing, and spend per approved task | Pure; the numbers behind `auto-mate stats`, the measurement any claim about token efficiency has to rest on |
| `evals/` (package) + `evals/corpus/` | Corpus loading, a hidden grader, three arms (single call, retry, the real loop), a runner with a hard spending cap, and the comparison report | Measurement outside the test suite: it is the one place real quota is spent on purpose, only from the command line, never under pytest |
| `plane.py` | Plane work-item client (stdlib `urllib`), the presigned image upload, and idempotent `publish` | The one outward-facing integration; deliberately not behind an interface until a second tracker exists |
| `skills.py` + `skills/*/SKILL.md` | Packaged Claude Code slash command and its installer | The interview is a conversation, so it lives in the user's own session, not in a stateless agent call. Its text is Simplified Technical English; a test pins its length limits and its safety rules |

## State machine

```
CREATED -> PLANNING -> AWAITING_PLAN_APPROVAL -> IMPLEMENTING -> VERIFYING -> EVALUATING -> AWAITING_APPROVAL -> COMPLETED
               ^              |   |                 ^   |                       |
               +--- revise ---+   |                 |   +--> ITERATING <--------+        any active state -> FAILED | CANCELLED
                                  +--> VERIFYING    +--------+
```

There is no `PLANNING -> IMPLEMENTING` edge: the only ways into implementation start at the human plan gate. A test
walks the transition table and fails if a route that avoids the gate ever appears.

`IMPLEMENTING -> ITERATING` exists for one case: the implementer's reply was malformed even after its single
repair attempt, so there is nothing to verify. Terminal states cannot re-enter active execution except through
the explicit `resume` recovery, which is only legal from `FAILED` into an active phase. Every transition is
persisted with a timestamp and reason in the `transitions` table.

## Who decided

Each human decision is a row in the `approvals` table (plan approved, rejected or revised; result approved or rejected): who, what
it was about (the plan version and its hash, or the result's iteration), the reason when there is one, when, and whether a
terminal was attached. The name is the account the operating system reports (`pwd`), never the `USER` variable, which anyone can
set. "Interactive" means both ends of the CLI were a terminal, so a script, or a test the agent wrote, that calls
`auto-mate approve --yes` is recorded as such. It is a record and not authentication: whoever can run the CLI as this user can make
the same call, and the platform cannot tell a person from a determined script, only whether a terminal was involved.

The record is a separate table on purpose. `CREATE TABLE IF NOT EXISTS` gives older databases the table when they are opened, and
an older release never reads it, so (unlike the token columns) it does not stop an older install from reading the database; this
was checked against the previous release. The evaluation harness plays the human and records itself as `eval-autopilot`.

## The plan gate

1. `run` creates the worktree and starts the planner as a **read-only investigator** (the same permissions as before).
   Its report (`investigation-vN.json`) holds: what the code does today, each point with `Evidence(path, lines, quote)`;
   discrepancies where a comment or doc disagrees with the code; the impact on callers, data, tests and docs; a mandatory
   security assessment; the plan; and `files_in_scope`. The code is the source of truth, so a discrepancy is reported
   and never silently resolved in favour of a comment.
2. `AgentRunner` calls `verify_evidence` as a validator. A wrong path, line range or quote is fed back for the single
   repair attempt the runner already has; a second failure stops the task as `agent_execution` (fail closed).
   Citations are read with `git show <base_sha>:<path>`, never from a working tree, so they cannot leave the repository
   and cannot change underneath the check. Size caps bound the work a hostile report can cause.
3. The task waits in `AWAITING_PLAN_APPROVAL` with `plan_version` and `plan_hash` set and `plan_approved_at` empty.
   Only `plan approve` (a human at the CLI) sets it. `plan revise` re-runs the investigation with the human's feedback and
   produces `vN+1`; approval of an older version no longer applies.
4. Before every implementation run the orchestrator re-reads the report and compares its sha256 with `plan_hash`; a
   missing or edited file refuses to run. The implementer works under the same permissions as before, and its changes
   are compared with `files_in_scope`: anything outside it, or an explicit scope request from the implementer, writes
   `scope-request.json`, withdraws the approval and returns the task to the gate. Approving an extension creates `vN+1`
   and goes straight to verification of the work already done.
5. Acceptance criteria: those supplied with the task or ticket stay binding. If there are none, approving the plan
   is the confirmation of the planner's proposed criteria (this replaces the old criteria prompt and `run --yes`).

What this does not claim: the evidence check proves a quote exists where the report says, not that the model drew the
right conclusion from it. That is why the human reads the report, and why a discrepancy list is part of it.

## Token accounting

Every model invocation stores what it consumed: `AgentExecution.usage` holds tokens per model (input, output, cache
read, cache write, and the engine's cost estimate), the number of turns and the API time, and `attempt` is 2 for the
one repair re-ask after a malformed or unverifiable reply. The Claude adapter reads them from the CLI's result object
(`_usage` in `executors/claude.py`); the engine-neutral contract only carries the `Usage` model.

- It is best-effort and never breaks a run: a missing, renamed or corrupt field reads as nothing (counts clamp to 0 or
  a ceiling), and the call is recorded without usage.
- A call that is killed (timeout, Ctrl-C) or fails before the CLI answers reports nothing. `auto-mate stats` counts
  those calls instead of guessing, so its totals are a floor, not an estimate. The task budget (`task_budget_usd`) has
  the same blind spot: it only sums costs that were reported.
- `auto-mate stats` answers "where did the tokens go" per role and per model, and "what does one approved task cost":
  all spend, including failed and rejected tasks, divided by the number of approved ones.
- Databases created before this existed are upgraded by `Store._migrate` (additive: two new columns); their old rows
  read as "first attempt, no token data". An older `auto-mate` cannot read a database that a newer one has upgraded, so
  upgrade every installed copy together.

## Failure classes and retries

`implementation`/`verification` are the only retryable classes and only the implementer acts on feedback.
`agent_execution`, `timeout`, `configuration`, `usage_limit`, `user_cancellation`, `interrupted` and `internal`
stop the task. Malformed planner/verifier output stops as `agent_execution`. `FailureClass.retryable` is the single
definition of this policy and `LoopController` is its only consumer. A usage-limit stop and a required-check timeout
are resumable; exhausting the iteration budget is not.

## Isolation (the part that matters most)

1. Work happens in `git worktree add -b auto-mate/<id> <path> <HEAD sha>`. A dirty checkout, non-git path, or repo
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
/build-fix-refactor-chore  (user's interactive Claude Code session: interview, draft, human confirmation)
        │  JSON on stdin
        ▼
auto-mate ticket create  ── validates (TicketDraft) ──► projects/<slug>/tickets/<id>.json
  [--attach IMAGE ...]                                    + tickets/<id>/attachments/<hash>.<ext>
        │                                                          │ optional, human-confirmed
        │                                                          ▼
        │                                                   ticket publish ──► Plane work item
        │                                                                      + image attachments
        ▼
auto-mate run --ticket <id>  ──►  Task(ticket_id, description, binding criteria)  ──►  the loop (unchanged)
```

The orchestrator stays ticket-agnostic except for one thing: the CLI loads the ticket and passes description,
criteria and the link, and before the planner investigates, the orchestrator re-verifies the ticket's evidence
images (`_evidence`). `Task.ticket_id` is the only addition to the loop's data model (added to existing databases by
an additive, idempotent migration). A ticket's status is derived from its tasks, never stored.

Evidence images. They are validated by content (PNG, JPEG, GIF or WebP; never SVG), size-limited, stored under a
name generated from their hash, and re-checked (regular file, size, sha256) every time they are used, so a swapped
file fails closed. Two things consume them. `publish` uploads them to Plane in Plane's three-step presigned flow:
the storage address is chosen by Plane, so it must be https, receives no API key and may not redirect; per-image
state on the ticket means a retry uploads only what is missing. The planner (and only the planner) is given one
extra read-only rule for that ticket's image folder, so it can look at them; text inside an image is data, like
every other ticket field, and an image can never be cited as evidence because citations must be repository files.

The implementer cannot see images, so the plan carries them in words: `plan.image_notes` holds one note per image (what it
shows, and whether the code agrees). `verify_image_notes` rejects a plan that skips, repeats or invents a note (one repair
attempt, like a bad citation), `plan show` prints the notes next to the images' location for the human to compare, and the
implementer receives them in the plan JSON, marked as a claim to check rather than an instruction.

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
- `modelUsage` is the complete per-model token tally: its `costUSD` values add up to `total_cost_usd` exactly (two live
  calls, one through the adapter). The top-level `usage` block counted fewer tokens for the same call (20 input tokens
  against 625 in one sample), so the platform reads `modelUsage` and falls back to `usage` only when it is missing.
- Asked to "reply with a JSON object", the model passes its whole reply to the CLI's `StructuredOutput` tool as one string under the
  key `input`. The CLI rejects it ("must have required property ...; must NOT have additional properties") and the model regenerates
  the reply: 1 to 2 wasted replies per planner call (5 of 5 baseline probes), about 40% of the call's cost and 45% of its time.
  Told instead to call the tool with the report's fields as its top-level arguments, 0 of 5 probes failed; the same task cost about
  $0.12 and 32 s per planner call instead of $0.20 and 56 s, and the reports were equivalent (schema-valid, 0 citation problems, the
  same files in scope). The prompts now say so (with the old sentence kept as the fallback for a CLI without the tool).
- Tried and rejected: dropping the duplicated schema text from the prompt saves about $0.025 per call but failed one of three probes
  (a retry costs about twice that), so the schema stays. `--exclude-dynamic-system-prompt-sections` recovered only about 700 tokens of
  cache reuse across directories, so it is not used. Planner and verifier already offer identical tools, and each model has its own
  cache, so unifying tool lists across roles would gain nothing.
- A near-empty call (`smoke-test`: Haiku, no tools) used 628 input and 4,156 cache-write tokens, about a cent: that is
  roughly the fixed cost every invocation carries before its prompt. Measure it again after a Claude Code upgrade.
- `permission_denials` lists blocked calls while the run still "succeeds"; the platform logs them.
- Prompts go via stdin so they never appear in `ps`.
- A `Read(//abs/dir/**)` rule (double slash = absolute path) grants read access to exactly that directory, images
  included. Under `dontAsk`, with the platform's flags, a sibling directory, a `dir/../sibling` traversal and a symlink
  inside `dir` pointing outside it were all denied. This is how the planner is given a ticket's evidence images.
