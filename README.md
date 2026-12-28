# Loop Engineering

A local-first engineering loop driven by [Claude Code](https://docs.claude.com/en/docs/claude-code).
Give it a task and a git repository. It plans, implements in an **isolated git worktree**, verifies
independently with *your* test/build/lint commands, evaluates against mandatory quality gates, feeds
structured failures back for another iteration (bounded), and then **stops for your approval**.

**Stage A scope:** one sequential loop. Planner, implementer and verifier are *separate Claude Code
invocations with different instructions and permissions*. They are not independent autonomous agents.
No server, UI, Docker or external database. See [docs/architecture.md](docs/architecture.md) for how
this grows into a multi-agent platform.

```
task -> validate -> worktree -> PLAN -> IMPLEMENT -> VERIFY -> EVALUATE --pass--> AWAITING_APPROVAL -> (you) -> COMPLETED
                                           ^                      |
                                           +-- structured feedback+--fail (max 5, never blind retries)
```

## Requirements

- macOS or Linux (uses `flock`/process groups; not Windows)
- [uv](https://docs.astral.sh/uv/) (provisions Python 3.11+), `git`
- Claude Code CLI, logged in (`claude auth login`). A subscription login is the default; API keys in
  your environment are *stripped* from agent runs unless you set `claude.auth: api_key`.

## Install

```bash
git clone <this repo> && cd loop-engineering
uv sync                       # creates .venv with Python >=3.11
uv run loop-engineering --help
# or install the command globally:
uv tool install .
```

## Quickstart

```bash
loop-engineering init                          # creates ~/.loop-engineering with a default config
loop-engineering doctor --repo ~/code/my-app   # checks python, git, claude CLI + login, repo, verification config
```

Tell the platform how your repository is verified. It never guesses. Either commit a
`.loop-engineering.yaml` to the repo (read from `HEAD`) or put the same keys in
`~/.loop-engineering/projects/<slug>/config.yaml`:

```yaml
verification:
  checks:
    - {name: tests, kind: test, command: [uv, run, pytest, -q]}
    - {name: lint,  kind: lint, command: [uv, run, ruff, check, .], required: false}
```

More examples (Python, Node, Maven) are in [docs/configuration.md](docs/configuration.md) and `examples/`.

```bash
cd ~/code/my-app            # must be a git repo with a clean working tree and at least one commit
loop-engineering run --task "Add retry with backoff to the HTTP client" \
  -c "Failed requests are retried up to 3 times with exponential backoff" \
  -c "There is a unit test covering the retry path"
```

Without `-c`, the planner proposes acceptance criteria and **you confirm them** before anything is
implemented (`--yes` accepts them for scripting). When the loop finishes you get:

```
Verified. Task 20261228-082747-44be is waiting for your approval (nothing committed, merged or pushed).
  review:  cd <worktree> && git diff <base>
  accept:  loop-engineering approve 20261228-082747-44be
  decline: loop-engineering reject 20261228-082747-44be --reason ...
```

```bash
loop-engineering approve <id>          # asks: approve? then: commit to the task branch? (default: no)
loop-engineering clean <id>            # remove the worktree when you are done (branch kept if it has commits)
```

Merging is always yours: the platform never merges, pushes, deploys or touches your branch.

## Commands

| Command | What it does |
| --- | --- |
| `init` | Create the platform home and default config |
| `doctor [--repo PATH]` | Check prerequisites; warns about API-key env vars, dirty tree, missing check executables |
| `run --task T [-c C]... [--repo PATH] [--yes] [--max-iterations N] [--model M] [--effort E]` | Start a task and run the loop until it needs you |
| `history [--all-projects]` | Tasks, newest first (current project by default) |
| `task show ID` / `task iteration ID N` | State timeline, iterations, agent invocations (tier/model/effort/cost) / one iteration in detail |
| `report ID` | The final engineering report (`runtime/tasks/ID/final-report.md`) |
| `approve ID [--commit/--no-commit] [-m MSG] [--yes]` | Human approval gate; optional **local** commit on the task branch |
| `reject ID --reason R` | Decline a verified task |
| `cancel ID` | Stop a running task cleanly (or cancel an idle one) |
| `resume ID` | Explicit recovery of a FAILED task: shows what it found in the worktree first, then asks |
| `clean ID [--force]` | Remove the worktree; never drops a branch holding commits; `--force` discards uncommitted work |
| `project list\|show\|remove` | Manage registered projects; `remove --purge` asks before deleting data |
| `smoke-test` | Optional live check of the real Claude Code integration (one cheap call) |

Commands that take a task id find the owning project automatically, so they work from any directory.
Exit codes: `0` ok / awaiting approval, `1` failed, `3` cancelled, `130` interrupted.

## Safety model

- Never touches your checkout or branch: work happens in a **git worktree** on branch `loop/<task-id>`
  created from your committed `HEAD`. A dirty checkout, a non-git path, or a repo with no commits is refused.
- Never pushes, merges or deploys. A commit happens only if you say yes at `approve`, and only on the task
  branch (`commit` refuses the main checkout or any other branch).
- Agents run with `--permission-mode dontAsk`: anything not allow-listed is denied and they cannot ask for more.
  Planner and verifier are read-only (config rejects write tools). The implementer gets edit tools plus
  exactly your configured check commands. A platform-owned deny list blocks `git push/merge/commit/...`.
- File access is **confined to the task worktree** with path-scoped rules (`Read(./**)`, `Edit(./**)`, `Write(./**)`;
  `Grep`/`Glob` are governed by the `Read` rule). This was tested live against Claude Code 2.1.220: absolute paths,
  `../` traversal, symlinks, `Grep`, `Glob` and `git diff --output=` all failed to escape. A *bare* `Write`/`Read`/`Grep`
  rule does reach outside the directory, which is why the platform generates the scoped form itself.
- Verification commands come only from configuration (never from an agent), run as argv arrays (no shell)
  with an allow-listed environment, in the worktree, with timeouts. A repo-committed config can only set
  `verification.checks|timeout_seconds` and `context.hints`, never safety settings.
- Each agent call is stateless: `--no-session-persistence --setting-sources project,local --strict-mcp-config`
  keep your global hooks/plugins/MCP servers/CLAUDE.md out (verified against Claude Code 2.1.220).
- Secrets: known token shapes and `*_KEY/TOKEN/SECRET=...` assignments are redacted from logs, reports and stored output.
- Untrusted text (tasks, notes, repo content, test output, agent replies) enters prompts inside `<<<DATA ... DATA>>>`
  blocks, and lookalike markers inside that text are rewritten (`DATA>>>` becomes `DATA[>>>]`) so it cannot close a block
  or forge another. This is a mitigation, not a boundary: what limits an agent that is misled anyway is the permission
  model above (read-only roles, worktree-confined files, no network, platform-run checks, your approval).
- A score can never override a failed gate; the evaluator never trusts the implementer's claims.

## Where things live

```
~/.loop-engineering/
  config.yaml                     global config
  locks/                          flock files (a held lock = that task has a live process)
  projects/<repo>-<hash>/         one directory per repository: nothing is shared between projects
    loop.db                       SQLite (tasks, iterations, executions, verification results, transitions)
    config.yaml                   private per-project overrides
    context/notes.md              your notes, injected into prompts (capped at 8 KB)
    worktrees/<task-id>/          isolated checkouts
    runtime/tasks/<task-id>/      task.json, plan.json, iterations/iteration-N/*, final-report.md
```

## Development

```bash
uv run pytest            # ~190 tests, no Claude subscription or network needed
uv run mypy              # strict-enough typing gate over src/ (clean)
uv run ruff check src    # lint
loop-engineering smoke-test   # optional, uses a little real quota
```

Tests run the real orchestrator, git worktrees, SQLite and check subprocesses. Only the AI engine is
scripted (`tests/fakes.py`). See [docs/progress.md](docs/progress.md) for the build log and live-run notes.

## Known limitations

- **Not an OS sandbox.** Confinement is enforced by Claude Code's permission layer and is only as strong as it is (re-verify after CLI upgrades). Commands you configure as checks run with your user's privileges, like your own test suite.
- Checks run in a **fresh worktree**: untracked/ignored files (`.venv`, `node_modules`, `.env`) are not copied. Use checks that install what they need (`uv run ...`, or an `npm ci` check before `npm test`).
- Anything untracked and not ignored counts as a change, so repos must `.gitignore` build artifacts.
- Failing-test extraction understands pytest-style summaries; other frameworks get the raw output tail as feedback.
- Concurrent tasks in one project get separate worktrees but there is no conflict detection between their branches (Stage C).
- On a subscription, cost figures are API-equivalent *estimates*; parallel tasks share your usage quota. A usage-limit stop is recorded as `usage_limit` and is resumable.
- The verifier reviews statically; test results come from the platform's own check runs.
- `.loop-engineering.yaml` commands run on your machine like your test suite does; review them like code.
- POSIX only.
