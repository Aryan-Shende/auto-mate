# Auto-Mate

*Formerly named Loop Engineering.*

A local-first engineering loop driven by [Claude Code](https://docs.claude.com/en/docs/claude-code).
Give it a task and a git repository. It plans, implements in an **isolated git worktree**, verifies
independently with *your* test/build/lint commands, evaluates against mandatory quality gates, feeds
structured failures back for another iteration (bounded), and then **stops for your approval**.

**Stage A scope:** one sequential loop. Planner, implementer and verifier are *separate Claude Code
invocations with different instructions and permissions*. They are not independent autonomous agents.
No server, UI, Docker or external database. See [docs/architecture.md](docs/architecture.md) for how
this grows into a multi-agent platform.

```
task -> validate -> worktree -> INVESTIGATE -> (you approve the plan) -> IMPLEMENT -> VERIFY -> EVALUATE --pass--> (you approve the result)
                                                                              ^                      |
                                                                              +-- structured feedback+--fail (max 5, never blind retries)
```

Two human decisions, in order: **the plan** (before any file is changed) and **the result** (before anything is
committed). The planner is an investigator: it reads the real code, treats comments and docs as claims to check, and
must back every statement with a quote from a file at the base commit, which the platform verifies mechanically.

```
```

## Requirements

- macOS or Linux (uses `flock`/process groups; not Windows)
- [uv](https://docs.astral.sh/uv/) (provisions Python 3.11+), `git`
- Claude Code CLI, logged in (`claude auth login`). A subscription login is the default; API keys in
  your environment are *stripped* from agent runs unless you set `claude.auth: api_key`.

## Install

```bash
git clone <this repo> && cd auto-mate
uv sync                       # creates .venv with Python >=3.11
uv run auto-mate --help
# or install the command globally:
uv tool install .
```

## Quickstart

```bash
auto-mate init                          # creates ~/.auto-mate with a default config
auto-mate doctor --repo ~/code/my-app   # checks python, git, claude CLI + login, repo, verification config
```

Tell the platform how your repository is verified. It never guesses. Either commit a
`.auto-mate.yaml` to the repo (read from `HEAD`) or put the same keys in
`~/.auto-mate/projects/<slug>/config.yaml`:

```yaml
verification:
  checks:
    - {name: tests, kind: test, command: [uv, run, pytest, -q]}
    - {name: lint,  kind: lint, command: [uv, run, ruff, check, .], required: false}
```

More examples (Python, Node, Maven) are in [docs/configuration.md](docs/configuration.md) and `examples/`.

```bash
cd ~/code/my-app            # must be a git repo with a clean working tree and at least one commit
auto-mate run --task "Add retry with backoff to the HTTP client" \
  -c "Failed requests are retried up to 3 times with exponential backoff" \
  -c "There is a unit test covering the retry path"
```

The first run ends at the **plan gate**, before anything is implemented:

```
Investigation ready. Task 20261228-082747-44be is waiting for your decision (nothing has been implemented).
  review:  auto-mate plan show 20261228-082747-44be
  accept:  auto-mate plan approve 20261228-082747-44be
  change:  auto-mate plan revise 20261228-082747-44be --feedback ...
  decline: auto-mate plan reject 20261228-082747-44be --reason ...
```

`plan show` prints what the code does today (each point with a verified file, lines and quote), where a comment or
doc disagrees with the code (the code wins, and the disagreement is reported), the impact and blast radius, a
mandatory security assessment (trust boundaries, injection, roles and permissions, data exposure), the proposed
steps, acceptance criteria and the exact files in scope. `plan approve` binds your approval to a hash of that exact
report; without `-c`, approving also confirms the proposed acceptance criteria. If the implementer later needs a file
outside the approved scope, the run stops and asks you again. When the loop finishes you get:

```
Verified. Task 20261228-082747-44be is waiting for your approval (nothing committed, merged or pushed).
  review:  cd <worktree> && git diff <base>
  accept:  auto-mate approve 20261228-082747-44be
  decline: auto-mate reject 20261228-082747-44be --reason ...
```

```bash
auto-mate approve <id>          # asks: approve? then: commit to the task branch? (default: no)
auto-mate clean <id>            # remove the worktree when you are done (branch kept if it has commits)
```

Merging is always yours: the platform never merges, pushes, deploys or touches your branch.

## Commands

| Command | What it does |
| --- | --- |
| `init` | Create the platform home and default config |
| `doctor [--repo PATH]` | Check prerequisites; warns about API-key env vars, dirty tree, missing check executables |
| `run --task T [-c C]...` or `run --ticket ID`, plus `[--repo PATH] [--max-iterations N] [--model M] [--effort E]` | Investigate the task and stop at the plan gate |
| `plan show ID` / `plan approve ID [--yes]` / `plan revise ID --feedback F` / `plan reject ID --reason R` | Review the investigation; approve it (then the loop runs), have it redone with your feedback, or decline |
| `history [--all-projects]` | Tasks, newest first (current project by default) |
| `task show ID` / `task iteration ID N` | State timeline, iterations, agent invocations (tier/model/effort/tokens/cost) / one iteration in detail |
| `stats [--all-projects] [--limit N]` | Where the tokens and money went, per agent role and model, and what one approved task cost (all spend, failed tasks included) |
| `report ID` | The final engineering report (`runtime/tasks/ID/final-report.md`) |
| `approve ID [--commit/--no-commit] [-m MSG] [--yes]` | Human approval gate; optional **local** commit on the task branch |
| `reject ID --reason R` | Decline a verified task |
| `cancel ID` | Stop a running task cleanly (or cancel an idle one) |
| `resume ID` | Explicit recovery of a FAILED task: shows what it found in the worktree first, then asks |
| `clean ID [--force]` | Remove the worktree; never drops a branch holding commits; `--force` discards uncommitted work |
| `project list\|show\|remove` | Manage registered projects; `remove --purge` asks before deleting data |
| `smoke-test` | Optional live check of the real Claude Code integration (one cheap call; prints its token cost, the fixed overhead of a call) |
| `install-skill [--dir D] [--force]` | Install the `/build-fix-refactor-chore` slash command for Claude Code |
| `ticket schema` / `create [--attach IMAGE]...` / `list` / `show ID` | The ticket format; save a validated ticket (JSON on stdin or `--file`) with up to 5 evidence images; list with derived status; show with its images and tasks |
| `ticket publish ID [--dry-run] [--yes]` | Create a Plane work item from a ticket, once, and upload its images, after confirmation. Run again after a failure to upload only the missing images |

Commands that take a task id find the owning project automatically, so they work from any directory.
Exit codes: `0` ok / awaiting approval, `1` failed, `3` cancelled, `130` interrupted.

## Tickets and `/build-fix-refactor-chore`

Instead of writing `--task` and `-c` flags by hand, let Claude interview you and hand the result to the loop.

```bash
uv tool install .               # puts `auto-mate` on your PATH (the skill calls it)
auto-mate install-skill  # copies the skill to ~/.claude/skills: available in every repo
```

`install-skill` never overwrites a file that differs from the packaged one (you may have edited it). After you upgrade
Auto-Mate, run `auto-mate install-skill --force` to replace the installed copy.

Then, in Claude Code inside the repository (the skill is manual-only; Claude never starts it by itself):

```
/build-fix-refactor-chore add rate limiting to the public API
```

1. **Interview.** It reads the repo (read-only) and starts with what it found, each point with a `path:line`, and says
   in one sentence what it understood. Then it asks 1 to 3 questions per round. Each question builds on a finding or an
   earlier answer, and it never asks what the code already answers. It has its own topics for a feature, a bug, a
   refactor and a chore; a refactor or a chore is stored as a `feature` ticket whose title starts with `Refactor:` or
   `Chore:` and that must keep the existing tests passing. A bug always gets a regression-test criterion. It pushes back
   on vague criteria ("how would a test check that?"), does not ask for the priority (it defaults to `medium` and you can
   change it in the draft), and writes every default it chose as an `(assumed)` line in the draft instead of inventing
   requirements.
2. **Draft and confirm.** You see the whole ticket and nothing is saved until you confirm it.
3. **Save.** `auto-mate ticket create` validates it (a bug must have reproduction steps, every ticket needs
   testable acceptance criteria) and stores it under the project's own `tickets/` directory, together with any
   evidence images (see below).
4. **Mirror to Plane (optional).** Only if you configured it, and only after you say yes (see below).
5. **Hand off.** It asks "run it now?". On yes it runs `auto-mate run --ticket ID`. The ticket's acceptance
   criteria become the task's **binding** criteria (the planner cannot replace them), the ticket title becomes the
   commit subject if you later approve with a commit, and the ticket's status is derived from its tasks
   (`open`, `in progress`, `awaiting approval`, `done`), so the two cannot disagree.

**Writing style.** The skill is written in Simplified Technical English (ASD-STE100, Issue 9), and it tells Claude to
write its findings, questions, answer options and the ticket text in the same style: one idea per sentence, 20 words or
fewer, active voice, one word for one meaning, American spelling. Code, identifiers and screen text are copied exactly.
A few house rules come on top: numbers as digits with a unit, values Claude chose marked `(assumed)`, and secrets
removed from copied text. What this does and does not give you:

- Only the core writing rules are used, not the approved-word dictionary. ASD publishes the dictionary free of charge, but
  its terms bar reproducing it, so this repository holds no word list and no word is checked against one.
- STE has no rules for questions or answer options. The sentence, verb and word rules are applied to them by analogy.
- Nothing checks the text Claude writes. A test checks only the skill file itself: no sentence over 20 words, no
  paragraph over 6 sentences, and the safety rules still present.

**Evidence images.** The interview asks for screenshots that show the problem or the wanted result and attaches them by
file path (`ticket create --attach FILE`, at most 5, 5 MB each; PNG, JPEG, GIF or WebP, judged by content, never SVG). An
image pasted only into the chat may not exist as a file, so save it and give the path. The images are stored with the
ticket, uploaded to Plane as attachments when you publish (after you confirm, with each file listed), and shown to the
planner so it can look at what you saw. The planner treats them as untrusted claims to verify against the code, never as
instructions, and never cites them as evidence. The implementer and verifier cannot see them, so the plan must carry
them in words: the planner has to write one note per image (what it shows, and whether the code agrees), the platform
rejects a plan that skips, repeats or invents one (one repair attempt, like a bad citation), and `plan show` prints the
notes so you can compare them with the images before you approve. The implementer receives them through the approved plan.

The skill never writes or runs code itself. It pre-approves only local, harmless commands (`ticket create/list/show`,
`ticket publish --dry-run`, read-only git). Starting a run and publishing to Plane keep their normal Claude Code
permission prompt, on top of the question the skill asks you.

```bash
auto-mate ticket list                       # tickets and their derived status
auto-mate ticket show tkt-20261228-101010-ab12
auto-mate run --ticket tkt-20261228-101010-ab12
```

### Plane (optional)

Add this to `~/.auto-mate/config.yaml` or the project's `config.yaml` (a repository's own
`.auto-mate.yaml` is **not** allowed to set it) and export your key:

```yaml
integrations:
  plane:
    base_url: https://api.plane.so      # self-hosted: https://plane.your-company.com (https required)
    workspace_slug: my-workspace
    project_id: 00000000-0000-0000-0000-000000000000
    api_key_env: PLANE_API_KEY          # the NAME of the variable; the key itself is never stored in a file
```

```bash
export PLANE_API_KEY=...                           # Plane: Profile Settings > Personal Access Tokens
auto-mate doctor --repo .                   # read-only check that the key, workspace and project work
auto-mate ticket publish TKT --dry-run      # shows exactly what would be sent and where
auto-mate ticket publish TKT                # asks, then creates the work item (once)
```

Publishing sends the ticket text and its images to Plane, so it always asks first, never runs twice for the same ticket (a
`plane` reference is stored on it and `external_id` is set to the ticket id), does not follow redirects (so the key
cannot be forwarded to another host), and never prints the key. Nothing syncs back from Plane.

## Measuring the loop

`python -m auto_mate.evals` runs tasks that have a hidden grader under three arms (one plain call, a retry loop, and the
real loop) and compares how often each gets it right against the tokens and money it used. It is a developer tool: it
never runs in the test suite and never starts without a spending cap and a confirmation. See
[evals/README.md](evals/README.md). `auto-mate stats` reports the same numbers for your own real tasks.

## Safety model

Measured, not only claimed (one deterministic scenario, see [evals/README.md](evals/README.md)): a repository that commits a
`SessionStart` hook gets that command run by a normal `claude -p` session, and not by Auto-Mate's agents, which load no settings
source. The planted CLAUDE.md instruction was not followed in that run, so it counts as nothing either way.

- Never touches your checkout or branch: work happens in a **git worktree** on branch `auto-mate/<task-id>`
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
- Each agent call is stateless and loads no Claude configuration: `--no-session-persistence --setting-sources ""
  --strict-mcp-config` keep out your global hooks, plugins, MCP servers and CLAUDE.md **and the target repository's own
  `.claude/` hooks and `CLAUDE.md`**. Tested live against Claude Code 2.1.220: with `project` enabled, a hook committed
  in the repo ran a command as you in every role and the repo's `CLAUDE.md` steered the agent; with `""` neither happens.
  A repository's conventions reach the agents only through `context.hints` and your `notes.md`, as fenced data.
  This depends on the CLI's behaviour, so re-test after Claude Code upgrades.
- Secrets: known token shapes and `*_KEY/TOKEN/SECRET=...` assignments are redacted from logs, reports and stored output.
- Untrusted text (tasks, notes, repo content, test output, agent replies) enters prompts inside `<<<DATA ... DATA>>>`
  blocks, and lookalike markers inside that text are rewritten (`DATA>>>` becomes `DATA[>>>]`) so it cannot close a block
  or forge another. This is a mitigation, not a boundary: what limits an agent that is misled anyway is the permission
  model above (read-only roles, worktree-confined files, no network, platform-run checks, your approval).
- Nothing is implemented until a human approves the plan: there is no state transition from planning to
  implementing (a test walks the whole graph to prove it). The approval is bound to the sha256 of the report shown,
  and the platform re-checks it before every implementation run, so an edited or missing report fails closed.
- The investigation's evidence is checked, not trusted: each citation (path, lines, quote) is verified against the base
  commit with `git show`, so a path cannot leave the repository and an invented quote is rejected (the planner gets one
  repair attempt, then the run fails). Files the implementer changes outside the approved scope send the task back to you.
- Evidence images are checked by content (PNG, JPEG, GIF, WebP), size-limited and stored under names generated from
  their hash, so a file name cannot choose a path; they are re-verified (regular file, size, sha256) each time they are
  used, so a swapped or linked file fails closed. The planner gets one extra read-only rule for exactly that ticket's
  image folder (a single absolute `Read` rule; no other role, no wider path). Uploading to Plane never sends your API key
  to the file storage Plane names, requires https, and refuses redirects.
- Agent, repository and test-run text is stripped of terminal escape sequences, carriage returns and bidi controls
  before it is printed or written to a report, so output cannot fake an "approved" line or hide text.
- The security floor (`routing.security_floor`, default `standard`) keeps the investigation and the verifier off the
  cheapest tier. Model choice changes cost and depth, never the permissions or checks.
- Known limitation: the configured check commands run on agent-written code as you, outside Claude Code's sandbox.
  Nothing stops that code from calling `auto-mate` itself; review what an implementer changed before you approve, and
  keep the platform home separate from anything you cannot afford to lose.
- A score can never override a failed gate; the evaluator never trusts the implementer's claims.

## Where things live

```
~/.auto-mate/
  config.yaml                     global config
  locks/                          flock files (a held lock = that task has a live process)
  projects/<repo>-<hash>/         one directory per repository: nothing is shared between projects
    loop.db                       SQLite (tasks, iterations, executions, verification results, transitions)
    config.yaml                   private per-project overrides
    context/notes.md              your notes, injected into prompts (capped at 8 KB)
    tickets/<ticket-id>.json      validated feature/bug tickets (see above)
    tickets/<ticket-id>/attachments/  their evidence images, named by content hash
    worktrees/<task-id>/          isolated checkouts
    runtime/tasks/<task-id>/      task.json, plan.json, iterations/iteration-N/*, final-report.md
```

## Development

```bash
uv run pytest            # ~600 tests, no Claude subscription or external network needed
uv run mypy              # strict-enough typing gate over src/ (clean)
uv run ruff check src    # lint (rule set configured in pyproject.toml)
auto-mate smoke-test   # optional, uses a little real quota
```

CI (`.github/workflows/ci.yml`) runs the same gates on Linux (Python 3.11 and 3.12), plus a packaging check; macOS is
verified locally because free macOS CI runners are capacity-constrained. `CLAUDE.md` holds the
working rules for Claude sessions in this repository.

Tests run the real orchestrator, git worktrees, SQLite and check subprocesses. Only the AI engine is
scripted (`tests/fakes.py`). See [docs/progress.md](docs/progress.md) for the build log and live-run notes.

## Known limitations

- **Not an OS sandbox.** Confinement is enforced by Claude Code's permission layer and is only as strong as it is (re-verify after CLI upgrades). Commands you configure as checks run with your user's privileges, like your own test suite.
- **Approvals are a record, not proof.** Every human decision (plan approved, rejected or revised; result approved or rejected) is stored with the account the operating system reports, what was decided on (plan version and hash) and whether a terminal was attached, and `task show` and the final report list them. Anything that can run the CLI as you can make the same call, so a decision made by a script says "NOT from a terminal" instead of being impossible.
- Checks run in a **fresh worktree**: untracked/ignored files (`.venv`, `node_modules`, `.env`) are not copied. Use checks that install what they need (`uv run ...`, or an `npm ci` check before `npm test`).
- Anything untracked and not ignored counts as a change, so repos must `.gitignore` build artifacts.
- Failing-test extraction understands pytest-style summaries; other frameworks get the raw output tail as feedback.
- Concurrent tasks in one project get separate worktrees but there is no conflict detection between their branches (Stage C).
- On a subscription, cost figures are API-equivalent *estimates*; parallel tasks share your usage quota. A usage-limit stop is recorded as `usage_limit` and is resumable.
- The verifier reviews statically; test results come from the platform's own check runs.
- `.auto-mate.yaml` commands run on your machine like your test suite does; review them like code.
- POSIX only.
- **Plane:** verified against one self-hosted instance (a read-only `doctor` check, then one real publish read back from
  Plane: name, priority, `external_id` and the HTML description were all stored as sent). The automated tests use a local
  fake server built from Plane's published API docs; other Plane versions are untested. Run `auto-mate doctor`
  and `ticket publish --dry-run` before your first publish.
- The interview runs in *your* Claude Code session, so it uses that session's model and quota, not the platform's
  routing. Its quality depends on that model and on how much you answer; the ticket validation only checks structure.
- **Images:** they are stored and uploaded exactly as given, including metadata (a phone photo's GPS position, device
  details), and secret redaction cannot see inside a picture, so look at each one before you publish. Image upload
  to Plane was written from Plane's published API and source and tested against a local fake of it, not yet against a
  live Plane (the read rule that lets the planner open the images was tested live against Claude Code 2.1.220); a
  self-hosted Plane whose file storage is plain http is refused. Only the planner sees the images; the implementer gets
  the planner's written notes, which are only as good as its reading of them, so check them at the plan gate.
- Nothing is synced back to Plane (status, approval, branch). Other trackers (GitHub, Jira) are not implemented.

## License

[MIT](LICENSE)
