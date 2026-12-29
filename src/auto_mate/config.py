"""Configuration models, layering and validation.

Layering (later wins): defaults < global config < repo ``.auto-mate.yaml``
(read from the repo's committed HEAD, verification-related keys only) < project config.
The repo file is editable by anyone with commit access, so it can never touch safety keys.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import Field, ValidationError, field_validator, model_validator

from auto_mate.errors import ConfigError
from auto_mate.models import Effort, Model, Tier

WEIGHT_KEYS = (
    "acceptance_criteria",
    "automated_tests",
    "regression_safety",
    "code_quality",
    "documentation",
)

# Keys a repository-committed file may set. Everything else is platform-owned.
REPO_ALLOWED_KEYS: dict[str, frozenset[str]] = {
    "verification": frozenset({"checks", "timeout_seconds"}),
    "context": frozenset({"hints"}),
}

READ_ONLY_GIT = ("diff", "status", "log", "show")
WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})


class ClaudeConfig(Model):
    executable: str = "claude"
    auth: Literal["subscription", "api_key"] = "subscription"
    timeout_seconds: int = Field(default=1800, ge=30)
    max_budget_usd: float = Field(default=5.0, gt=0)


class TierSetting(Model):
    model: str = Field(min_length=1)
    effort: Effort


def _default_tiers() -> dict[Tier, TierSetting]:
    return {
        Tier.ECONOMY: TierSetting(model="haiku", effort=Effort.LOW),
        Tier.STANDARD: TierSetting(model="sonnet", effort=Effort.MEDIUM),
        Tier.DEEP: TierSetting(model="opus", effort=Effort.HIGH),
    }


class RoutingConfig(Model):
    tiers: dict[Tier, TierSetting] = Field(default_factory=_default_tiers)
    allowed_models: list[str] = Field(default_factory=list)  # empty = any alias
    max_tier: Tier = Tier.DEEP
    planner_floor: Tier = Tier.STANDARD
    # The investigation and the verifier judge security. Their required output is identical for every model; this only
    # stops the weakest tier from being the one that judges it, whatever the task's complexity.
    security_floor: Tier = Tier.STANDARD

    @model_validator(mode="after")
    def _tiers_complete(self) -> RoutingConfig:
        missing = set(Tier) - set(self.tiers)
        if missing:
            raise ValueError(f"routing.tiers missing: {sorted(t.value for t in missing)}")
        if self.allowed_models:
            bad = {t.value: s.model for t, s in self.tiers.items() if s.model not in self.allowed_models}
            if bad:
                raise ValueError(f"routing.tiers use models outside allowed_models: {bad}")
        order = list(Tier)
        if order.index(self.security_floor) > order.index(self.max_tier):
            raise ValueError(f"routing.security_floor ({self.security_floor.value}) is above routing.max_tier ({self.max_tier.value})")
        return self


class LoopConfig(Model):
    max_iterations: int = Field(default=5, ge=1, le=20)
    max_concurrent_tasks: int = Field(default=3, ge=1, le=32)
    task_budget_usd: float = Field(default=25.0, gt=0)


class IsolationConfig(Model):
    mode: Literal["worktree"] = "worktree"
    require_clean_source: bool = True


class CheckConfig(Model):
    name: str = Field(min_length=1)
    kind: Literal["test", "build", "lint", "typecheck"]
    command: list[str] = Field(min_length=1)
    timeout_seconds: int | None = Field(default=None, ge=1)
    required: bool = True

    @field_validator("command")
    @classmethod
    def _argv_not_shell_string(cls, v: list[str]) -> list[str]:
        if any(not part for part in v):
            raise ValueError("command parts must be non-empty")
        if len(v) == 1 and any(c.isspace() for c in v[0]):
            raise ValueError(
                f"command {v[0]!r} looks like a shell string; give an argv list, "
                f"e.g. {v[0].split()!r}"
            )
        return v


DEFAULT_ENV_ALLOWLIST = [
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "TERM", "SHELL", "TZ",
]  # fmt: skip


class VerificationConfig(Model):
    timeout_seconds: int = Field(default=900, ge=1)
    checks: list[CheckConfig] = Field(default_factory=list)
    env_allowlist: list[str] = Field(default_factory=lambda: list(DEFAULT_ENV_ALLOWLIST))
    env_extra: list[str] = Field(default_factory=list)

    @field_validator("checks")
    @classmethod
    def _unique_names(cls, v: list[CheckConfig]) -> list[CheckConfig]:
        names = [c.name for c in v]
        if len(set(names)) != len(names):
            raise ValueError("verification check names must be unique")
        return v


class GatesConfig(Model):
    all_required_checks_pass: bool = True
    non_empty_diff: bool = True
    no_critical_findings: bool = True
    all_criteria_met: bool = True


class EvaluationConfig(Model):
    weights: dict[str, float] = Field(
        default_factory=lambda: dict(
            zip(WEIGHT_KEYS, (30.0, 25.0, 20.0, 15.0, 10.0), strict=True)
        )
    )
    pass_threshold: float = Field(default=80.0, ge=0, le=100)
    gates: GatesConfig = Field(default_factory=GatesConfig)

    @field_validator("weights")
    @classmethod
    def _weights_valid(cls, v: dict[str, float]) -> dict[str, float]:
        if set(v) != set(WEIGHT_KEYS):
            raise ValueError(f"weights must have exactly the keys {list(WEIGHT_KEYS)}")
        if any(w < 0 for w in v.values()) or abs(sum(v.values()) - 100) > 1e-6:
            raise ValueError("weights must be non-negative and sum to 100")
        return v


class AgentPermissions(Model):
    allowed_tools: list[str]
    allowed_bash: list[str] = Field(default_factory=list)  # extra Bash(...) patterns


def _read_only_git() -> list[str]:
    return [f"Bash(git {sub} *)" for sub in READ_ONLY_GIT]


class PermissionsConfig(Model):
    planner: AgentPermissions = Field(
        default_factory=lambda: AgentPermissions(
            allowed_tools=["Read", "Grep", "Glob"], allowed_bash=_read_only_git()
        )
    )
    implementer: AgentPermissions = Field(
        default_factory=lambda: AgentPermissions(
            allowed_tools=["Read", "Edit", "Write", "Grep", "Glob"], allowed_bash=_read_only_git()
        )
    )
    verifier: AgentPermissions = Field(
        default_factory=lambda: AgentPermissions(
            allowed_tools=["Read", "Grep", "Glob"], allowed_bash=_read_only_git()
        )
    )

    @model_validator(mode="after")
    def _read_only_roles(self) -> PermissionsConfig:
        for role, perms in (("planner", self.planner), ("verifier", self.verifier)):
            bad_tools = WRITE_TOOLS & set(perms.allowed_tools)
            if bad_tools:
                raise ValueError(f"permissions.{role} must be read-only; remove {sorted(bad_tools)}")
            for pattern in perms.allowed_bash:
                if not any(pattern.startswith(f"Bash(git {sub} ") for sub in READ_ONLY_GIT):
                    raise ValueError(
                        f"permissions.{role}.allowed_bash {pattern!r} is not a read-only git command"
                    )
        return self


class LoggingConfig(Model):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    json_format: bool = True


class StorageConfig(Model):
    runtime_root: Path | None = None
    worktree_root: Path | None = None


class ContextConfig(Model):
    max_bytes: int = Field(default=8192, ge=0)
    hints: list[str] = Field(default_factory=list)


_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class PlaneConfig(Model):
    """Where tickets are mirrored. Platform-owned: a repo-committed file cannot set it (that would let a
    repo redirect your tickets, and your API key header, to a host of its choosing)."""

    base_url: str = "https://api.plane.so"  # self-hosted: your own domain
    workspace_slug: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    project_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    api_key_env: str = Field(default="PLANE_API_KEY", pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")  # the key itself is never in a file
    timeout_seconds: int = Field(default=30, ge=1, le=300)

    @field_validator("base_url")
    @classmethod
    def _safe_url(cls, v: str) -> str:
        url = urlparse(v)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("base_url must be a full http(s) URL such as https://api.plane.so")
        if url.scheme == "http" and url.hostname not in _LOCAL_HOSTS:
            raise ValueError("base_url must use https (the API key travels in a header); plain http is only allowed for localhost")
        return v.rstrip("/")


class IntegrationsConfig(Model):
    plane: PlaneConfig | None = None


class Config(Model):
    claude: ClaudeConfig = Field(default_factory=ClaudeConfig)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    loop: LoopConfig = Field(default_factory=LoopConfig)
    isolation: IsolationConfig = Field(default_factory=IsolationConfig)
    verification: VerificationConfig = Field(default_factory=VerificationConfig)
    evaluation: EvaluationConfig = Field(default_factory=EvaluationConfig)
    permissions: PermissionsConfig = Field(default_factory=PermissionsConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    integrations: IntegrationsConfig = Field(default_factory=IntegrationsConfig)

    def validate_runnable(self) -> None:
        """Extra checks that only matter when a task is about to start."""
        required = [c for c in self.verification.checks if c.required]
        if not any(c.kind == "test" for c in required):
            raise ConfigError(
                "no required 'test' check is configured. Add verification.checks to the project "
                "config (see docs/configuration.md and examples/python.yaml); the platform never "
                "guesses how a repository is tested."
            )


# ------------------------------------------------------------------ loading


def read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return data


def check_repo_overrides(data: dict[str, Any]) -> None:
    for section, body in data.items():
        allowed = REPO_ALLOWED_KEYS.get(section)
        if allowed is None or not isinstance(body, dict):
            raise ConfigError(
                f".auto-mate.yaml: section {section!r} is not allowed in a repository file "
                f"(allowed: {sorted(REPO_ALLOWED_KEYS)}). Safety settings belong in the platform home."
            )
        extra = set(body) - allowed
        if extra:
            raise ConfigError(
                f".auto-mate.yaml: {section}.{sorted(extra)[0]} is not allowed in a "
                f"repository file (allowed under {section}: {sorted(allowed)})"
            )


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def merge_layers(*layers: dict[str, Any]) -> dict[str, Any]:
    """Later layers win; nested mappings merge key by key."""
    merged: dict[str, Any] = {}
    for layer in layers:
        merged = _merge(merged, layer)
    return merged


def build_config(*layers: dict[str, Any]) -> Config:
    merged = merge_layers(*layers)
    try:
        return Config.model_validate(merged)
    except ValidationError as exc:
        lines = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()]
        raise ConfigError("invalid configuration:\n  " + "\n  ".join(lines)) from exc


def load_config(
    *,
    global_path: Path | None = None,
    project_path: Path | None = None,
    repo_overrides: dict[str, Any] | None = None,
) -> Config:
    layers: list[dict[str, Any]] = []
    if global_path is not None and global_path.exists():
        layers.append(read_yaml(global_path))
    if repo_overrides:
        check_repo_overrides(repo_overrides)
        layers.append(repo_overrides)
    if project_path is not None and project_path.exists():
        layers.append(read_yaml(project_path))
    return build_config(*layers)


def default_config_yaml() -> str:
    return (resources.files("auto_mate") / "data" / "default_config.yaml").read_text()
