# Configuration

Config is YAML, validated with Pydantic (unknown keys are errors). `auto-mate init` writes the
fully commented defaults to `~/.auto-mate/config.yaml`.

## Layering and trust

Later wins:

1. built-in defaults
2. `~/.auto-mate/config.yaml` (global)
3. `.auto-mate.yaml` in the repository, read from **committed `HEAD`** (never the working tree, so an
   agent editing its worktree or your uncommitted edits cannot change verification)
4. `~/.auto-mate/projects/<slug>/config.yaml` (private, per project)

Anyone with commit access can edit layer 3, so it is restricted: only `verification.checks`,
`verification.timeout_seconds` and `context.hints` are accepted. Anything else (permissions, budgets, env
allow-list, model allow-list, gates, isolation) is rejected with an error. Safety settings live in layers 2 and 4.

A task will not start until at least one **required** check of kind `test` is configured; the platform never
guesses how a repository is tested.

## Reference (defaults shown)

```yaml
claude:
  executable: claude
  auth: subscription          # subscription | api_key (api_key keeps ANTHROPIC_API_KEY in agent runs)
  timeout_seconds: 1800       # per invocation
  max_budget_usd: 5.0         # per invocation; an API-equivalent estimate on a subscription

routing:                      # the orchestrator picks an abstract tier; only these aliases reach the CLI
  tiers:
    economy:  {model: haiku,  effort: low}
    standard: {model: sonnet, effort: medium}
    deep:     {model: opus,   effort: high}
  allowed_models: []          # empty = any alias; if set, tiers and --model pins must be inside it
  max_tier: deep              # routing never escalates above this
  planner_floor: standard
  security_floor: standard    # the investigation and the verifier never run below this tier

loop:
  max_iterations: 5           # 1..20
  max_concurrent_tasks: 3     # tasks with a live process across the platform home
  task_budget_usd: 25.0       # estimated spend across all invocations of one task

isolation:
  mode: worktree
  require_clean_source: true

verification:
  timeout_seconds: 900
  checks: []                  # see below
  env_allowlist: [PATH, HOME, USER, LOGNAME, LANG, LC_ALL, TMPDIR, TERM, SHELL, TZ]
  env_extra: []               # additional variable NAMES to pass to checks

evaluation:
  weights: {acceptance_criteria: 30, automated_tests: 25, regression_safety: 20, code_quality: 15, documentation: 10}
  pass_threshold: 80
  gates:                      # all default true; a failed gate blocks approval whatever the score
    all_required_checks_pass: true
    non_empty_diff: true
    no_critical_findings: true
    all_criteria_met: true

permissions:                  # tool allow-lists per role (planner/verifier must stay read-only)
  planner:     {allowed_tools: [Read, Grep, Glob]}
  implementer: {allowed_tools: [Read, Edit, Write, Grep, Glob], allowed_bash: []}
  verifier:    {allowed_tools: [Read, Grep, Glob]}

logging: {level: INFO, json_format: true}   # console is human-readable; the per-project loop.log is JSON lines
storage: {runtime_root: null, worktree_root: null}
context: {max_bytes: 8192, hints: []}
```

## Verification checks

```yaml
verification:
  checks:
    - name: tests            # unique
      kind: test             # test | build | lint | typecheck
      command: [uv, run, pytest, -q]   # argv list, NEVER a shell string
      required: true         # default; a failed/timed-out required check fails a mandatory gate
      timeout_seconds: 600   # optional per-check override
```

- Checks run **in order**, in the task worktree, with only the allow-listed environment. All run even if an
  earlier one fails, so feedback is complete.
- A required check that **times out** stops the task (not retried); evidence is kept and you can `resume` after
  raising the timeout. A missing executable is a configuration error, not a test failure.
- The implementer agent is told these exact commands and may run them (plus read-only `git`); everything else is denied.
- Checks run in a fresh worktree, so dependency installs matter (see examples).
- `["pytest -q"]` (one string with spaces) is rejected with a hint, because shell strings are never used.

### Python (uv)

```yaml
verification:
  checks:
    - {name: tests, kind: test, command: [uv, run, pytest, -q]}
    - {name: lint, kind: lint, command: [uv, run, ruff, check, .], required: false}
    - {name: types, kind: typecheck, command: [uv, run, mypy, src], required: false}
```

### Node

```yaml
verification:
  timeout_seconds: 1200
  checks:
    - {name: install, kind: build, command: [npm, ci]}          # worktrees start without node_modules
    - {name: tests, kind: test, command: [npm, test, --silent]}
    - {name: lint, kind: lint, command: [npm, run, lint], required: false}
```

### Maven

```yaml
verification:
  timeout_seconds: 1800
  env_extra: [JAVA_HOME, MAVEN_OPTS]
  checks:
    - {name: build, kind: build, command: [mvn, -B, -q, -DskipTests, package]}
    - {name: tests, kind: test, command: [mvn, -B, test]}
```

Go, Cargo, Gradle and others work the same way: declare the argv, mark what is required.

## Project notes

`~/.auto-mate/projects/<slug>/context/notes.md` is yours: conventions, gotchas, preferred commands.
It is injected into planner/implementer prompts together with a short history of previous tasks in the *same*
project (built from structured fields only: outcome, score, files, failed gates; never free-form agent text),
capped at `context.max_bytes`. Nothing crosses projects.

## Model and effort routing

The orchestrator chooses an abstract tier per invocation; the config maps tiers to model aliases and effort.

- Planner starts at `planner_floor`, or `deep` for very large requests, and never below `security_floor`.
- Implementer tier follows the plan's highest-rated step (low/medium/high -> economy/standard/deep).
- Each failed iteration escalates one tier (then one effort level at the top); an identical repeated failure
  jumps straight to `deep` with at least high effort. `max_tier` always caps it.
- The verifier's tier is never below the implementer's, and never below `security_floor` (default `standard`; it must
  not exceed `max_tier`). Set it to `economy` to opt out explicitly. It changes which model runs, never what it is
  allowed to do.
- `run --model M --effort E` pins a choice for every invocation (still checked against `allowed_models`).
- Every invocation records tier, model, effort and the reason, shown in `task show` and the final report.
- Spend is bounded by the remaining task budget passed to every call (`--max-budget-usd`), not by a per-tier forecast.

## Investigation and plan approval

There is nothing to configure beyond routing: the plan gate is always on and cannot be switched off, because a switch
would be a way to skip the human decision. Commands: `auto-mate plan show|approve|revise|reject ID`. `run --yes` no
longer exists (`plan approve --yes` skips only the confirmation prompt, never the approval itself). Files per task, under
`runtime/tasks/ID/`: `investigation-vN.json` and `.md` (versioned, never overwritten), `plan.json` (written on approval),
and `scope-request.json` when the implementer needed more than was approved.

## Plane integration (optional)

```yaml
integrations:
  plane:
    base_url: https://api.plane.so   # self-hosted: your own https URL. Plain http is accepted for localhost only.
    workspace_slug: my-workspace     # letters, digits, - and _
    project_id: 00000000-0000-0000-0000-000000000000
    api_key_env: PLANE_API_KEY       # name of the environment variable holding the key (default shown)
    timeout_seconds: 30
```

- **Platform-owned.** Like permissions and budgets, `integrations` is rejected in a repository's committed
  `.auto-mate.yaml`: otherwise a repository could point your tickets and your API key at a host of its choosing.
- **The key is never in a file.** It is read from the variable named by `api_key_env` at the moment of use.
- `auto-mate doctor` makes one read-only `GET` of the project's work items when Plane is configured.
- Redirects are never followed, because HTTP clients forward custom headers (your key) to the redirect target.
- Plane's limit is 60 requests/minute per key; a 429 is reported with the reset time and is not retried.
- **Images** are uploaded with Plane's three-step attachment flow (credentials, storage, mark uploaded). The key needs
  Plane's attachments scope (`projects.work_items.attachments:write`) as well as `projects.work_items:write`. Plane
  names the storage address: it must be https (plain http only for localhost), gets no API key and may not redirect.
  A self-hosted Plane whose file storage is plain http is therefore refused, with a message saying so.

## Tickets

`auto-mate ticket schema` prints the exact JSON Schema. Required: `kind` (`feature` or `bug`), `title`
(5-120 chars), `summary`, and `acceptance_criteria` (at least one, each a testable statement). Optional:
`out_of_scope`, `constraints`, `affected_areas`, `priority` (`urgent|high|medium|low|none`). A `bug` additionally
requires `repro_steps`, `expected_behavior` and `actual_behavior`. Tickets live in
`~/.auto-mate/projects/<slug>/tickets/<id>.json`; they are plain text, so keep secrets out of them.

Evidence images are not part of the JSON: pass them as `auto-mate ticket create --attach FILE` (repeatable). At most 5,
5 MB each, PNG, JPEG, GIF or WebP, judged by content rather than file name. Each is copied to
`tickets/<id>/attachments/<hash>.<ext>` (mode 600) and recorded on the ticket with its size and sha256. The files are
kept exactly as given, including metadata such as GPS or device information in a photo, and a screenshot can show
personal data or secrets that no text redaction can see: check them before you publish.
