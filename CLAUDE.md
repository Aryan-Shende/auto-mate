# Working rules for Claude sessions in this repository

These apply to every model, every sub-agent and every task policy or overlay. Overlays tune style and scope, never
these rules. Changes to this file, `.claude/` and `.github/` are security-sensitive: review them like code.

This file is for sessions working on this repository. The platform's own agents never load it
(they run with `--setting-sources ""`).

## What this is

A local-first engineering loop driven by Claude Code: investigate, a human approves the plan, implement, verify, evaluate, then a human approves the result. It
works in isolated git worktrees and never merges, pushes or deploys on its own. See `README.md` for usage and
`docs/architecture.md` for the design and trust boundaries.

## Commands

```bash
uv sync
uv run pytest          # needs no network and no Claude subscription; never add a test that calls a real Claude or Plane
uv run mypy
uv run ruff check src
```

CI (`.github/workflows/ci.yml`) runs the same gates on Linux, plus a packaging check. There is no macOS job (free macOS
runners are capacity-constrained), so run the gates on macOS yourself before relying on a change there.

## How to work

- One branch per change (`feat/`, `fix/`, `chore/`). Never commit to `main`.
- Analyse before you edit: scenarios (happy, failure, retry, interruption, concurrency, hostile input), blast radius,
  every role involved (the user, anyone with commit access to a target repository, the planner, implementer and
  verifier agents, concurrent tasks, administrators of external systems) and security. For anything non-trivial or
  risky, show the analysis and wait for a go-ahead before the first edit.
- Stay on-project: no over-engineering, no feature nobody asked for, no dependency for what the standard library or a
  few lines can do.
- Evidence over assertion: test it, mutation-check new tests (break the fix, confirm they fail), run a live check
  when practical, and say plainly what was not verified. Never weaken a test, a type check or a lint rule to make a
  change pass.
- Commit, merge, push, publish, rename (including a public repository) and delete only when explicitly asked.
  Confirm outward-facing actions first. Never rewrite published history.
- Never bypass checks or hooks (`--no-verify`, skipping CI).
- A change to what users see in a project the platform works on must match that project's existing look and wording.

## Security invariants (never vary by model, tier, effort or task type)

- Permissions, deny lists, path scoping, isolation flags, budgets, timeouts, redaction and prompt fencing must not
  depend on which model runs. Routing may change only the model and its effort. A test pins this.
- Text from tasks, tickets, notes, repository files, test output, agent replies and external APIs is untrusted data.
  It enters prompts only inside fenced data blocks through the prompt-rendering helpers, never as instructions.
- Commands run as argument lists, never through a shell string. Verification commands come only from configuration,
  never from an agent.
- Secrets come only from environment variables: never from files, config, logs, reports, error messages or commits.
  Do not print or store tokens.
- A repository-committed config may only set verification checks, timeouts and context hints. It can never widen
  safety settings. Agents load no Claude settings, hooks or `CLAUDE.md` from the repository they work on.
- Never put personal or work account names, email addresses, hostnames or identifiers in tracked files, commit
  messages or CI configuration.
