"""`loop-engineering doctor`: verify prerequisites and explain how to fix what is missing."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from loop_engineering import git
from loop_engineering.config import load_config
from loop_engineering.errors import LoopEngineeringError
from loop_engineering.executors.claude import ClaudeCodeExecutor
from loop_engineering.home import Home
from loop_engineering.plane import PlaneClient
from loop_engineering.session import load_project_config
from loop_engineering.verification import check_env

Status = Literal["ok", "warn", "fail"]
OPTIONAL_FLAGS = ("--model", "--effort", "--tools", "--json-schema", "--max-budget-usd", "--disallowedTools")


@dataclass
class DoctorResult:
    name: str
    status: Status
    detail: str


def run_doctor(home: Home, repo: Path | None = None) -> list[DoctorResult]:
    out: list[DoctorResult] = []

    def add(name: str, status: Status, detail: str) -> None:
        out.append(DoctorResult(name, status, detail))

    py = sys.version_info
    add("python", "ok" if py >= (3, 11) else "fail", f"{py.major}.{py.minor}.{py.micro}" + ("" if py >= (3, 11) else " (need 3.11+; `uv python install 3.12`)"))

    git_path = shutil.which("git")
    if git_path:
        version = subprocess.run([git_path, "--version"], capture_output=True, text=True, check=False).stdout.strip()
        add("git", "ok", version)
    else:
        add("git", "fail", "git not found on PATH; install it (isolation relies on git worktrees)")

    if not home.config_path.exists():
        add("platform home", "fail", f"{home.root} is not initialised; run `loop-engineering init`")
        return out
    add("platform home", "ok", str(home.root))
    try:
        cfg = load_config(global_path=home.config_path)
    except LoopEngineeringError as exc:
        add("global config", "fail", str(exc))
        return out
    add("global config", "ok", str(home.config_path))

    executor = ClaudeCodeExecutor(cfg.claude, cfg.routing)
    try:
        caps = executor.discover()
        missing = [f for f in OPTIONAL_FLAGS if not caps.has(f)]
        add("claude code cli", "ok" if not missing else "warn",
            f"{caps.version}" + (f"; optional flags missing (features degrade): {missing}" if missing else "; all required and optional flags present"))  # fmt: skip
        auth = executor.auth_status()
        if auth is None:
            add("claude auth", "warn", "could not read `claude auth status`; make sure you are logged in (`claude auth login`)")
        elif not auth.get("loggedIn"):
            add("claude auth", "fail", "not logged in; run `claude auth login`")
        else:
            plan = f", plan {auth['subscriptionType']}" if auth.get("subscriptionType") else ""
            add("claude auth", "ok", f"logged in via {auth.get('authMethod')}{plan}")
    except LoopEngineeringError as exc:
        add("claude code cli", "fail", str(exc))
    present = [v for v in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN") if v in os.environ]
    if present and cfg.claude.auth == "subscription":
        add("api key env", "warn", f"{present} set; they are stripped from agent runs so your subscription is used (set claude.auth: api_key to change)")
    elif cfg.claude.auth == "api_key" and "ANTHROPIC_API_KEY" not in os.environ:
        add("api key env", "fail", "claude.auth is api_key but ANTHROPIC_API_KEY is not set")

    effective = cfg  # config that applies to the Plane check: the repo's project config when one is given
    if repo is not None:
        try:
            repo_root, _, repo_cfg = load_project_config(home, repo)
        except LoopEngineeringError as exc:
            add("repository", "fail", str(exc))
            return out
        add("repository", "ok", str(repo_root))
        effective = repo_cfg
        try:
            repo_cfg.validate_runnable()
            add("verification config", "ok", ", ".join(f"{c.name}({c.kind})" for c in repo_cfg.verification.checks))
        except LoopEngineeringError as exc:
            add("verification config", "fail", str(exc))
        path = check_env(repo_cfg.verification).get("PATH")
        for check in repo_cfg.verification.checks:
            if shutil.which(check.command[0], path=path) is None:
                add(f"check '{check.name}'", "warn", f"executable {check.command[0]!r} not found on the restricted PATH; use an absolute path or fix PATH")
        dirty = git.status_lines(repo_root)
        add("working tree", "warn" if dirty else "ok", f"{len(dirty)} uncommitted change(s); tasks refuse to start until committed or stashed" if dirty else "clean")

    plane_cfg = effective.integrations.plane
    if plane_cfg is not None:
        client = PlaneClient(plane_cfg)
        if not client.api_key_present():
            add("plane", "fail", f"configured, but ${plane_cfg.api_key_env} is not set in the environment")
        else:
            try:
                client.check()  # read-only GET of the project's work items: creates nothing
                add("plane", "ok", f"{plane_cfg.base_url} workspace {plane_cfg.workspace_slug} project {plane_cfg.project_id} reachable with the configured key")
            except LoopEngineeringError as exc:
                add("plane", "fail", str(exc))
    return out
