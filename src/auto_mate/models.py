"""Pydantic models: persisted records, agent output schemas, evaluation results."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def utcnow() -> datetime:
    return datetime.now(UTC)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------- enums


class TaskStatus(StrEnum):
    CREATED = "CREATED"
    PLANNING = "PLANNING"
    AWAITING_PLAN_APPROVAL = "AWAITING_PLAN_APPROVAL"
    IMPLEMENTING = "IMPLEMENTING"
    VERIFYING = "VERIFYING"
    EVALUATING = "EVALUATING"
    ITERATING = "ITERATING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"

    @property
    def terminal(self) -> bool:
        return self in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)

    @property
    def active(self) -> bool:
        return self in (
            TaskStatus.PLANNING,
            TaskStatus.IMPLEMENTING,
            TaskStatus.VERIFYING,
            TaskStatus.EVALUATING,
            TaskStatus.ITERATING,
        )


class AgentRole(StrEnum):
    PLANNER = "planner"
    IMPLEMENTER = "implementer"
    VERIFIER = "verifier"


class Tier(StrEnum):
    ECONOMY = "economy"
    STANDARD = "standard"
    DEEP = "deep"


class Effort(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class RunStatus(StrEnum):
    """Status of a single agent execution or verification check."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    INTERRUPTED = "interrupted"


class ApprovalStatus(StrEnum):
    NOT_REQUIRED_YET = "not_requested"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


# ---------------------------------------------------------- persisted records


class FinalResult(Model):
    """Deterministic outcome summary; also the only source of project history context."""

    outcome: str  # final task status value
    iterations: int
    score: float | None = None
    files_changed: list[str] = Field(default_factory=list)
    failed_gates: list[str] = Field(default_factory=list)
    failed_checks: list[str] = Field(default_factory=list)


class Task(Model):
    task_id: str
    repository_path: str
    task_description: str
    acceptance_criteria: list[str] = Field(default_factory=list)
    status: TaskStatus = TaskStatus.CREATED
    current_iteration: int = 0
    maximum_iterations: int = 5
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    final_result: FinalResult | None = None
    # Platform bookkeeping beyond the spec's minimum fields.
    base_sha: str | None = None
    branch: str | None = None
    worktree_path: str | None = None
    failure_class: str | None = None
    failure_reason: str | None = None
    approval_status: ApprovalStatus = ApprovalStatus.NOT_REQUIRED_YET
    committed_sha: str | None = None
    pinned_model: str | None = None
    pinned_effort: str | None = None
    pid: int | None = None
    ticket_id: str | None = None
    plan_version: int | None = None  # latest investigation version proposed
    plan_hash: str | None = None  # sha256 of that version's file, fixed when it was proposed
    plan_approved_at: datetime | None = None  # set only by a human approving exactly that hash

    @field_validator("task_description")
    @classmethod
    def _description_not_blank(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 10:
            raise ValueError("task description must be at least 10 characters")
        return v

    @field_validator("acceptance_criteria")
    @classmethod
    def _criteria_clean(cls, v: list[str]) -> list[str]:
        cleaned = [c.strip() for c in v if c.strip()]
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("acceptance criteria must be unique")
        return cleaned

    @field_validator("maximum_iterations")
    @classmethod
    def _iterations_positive(cls, v: int) -> int:
        if not 1 <= v <= 20:
            raise ValueError("maximum_iterations must be between 1 and 20")
        return v


class Iteration(Model):
    iteration_id: int | None = None
    task_id: str
    iteration_number: int
    implementation_status: str = "pending"
    verification_status: str = "pending"
    evaluation_score: float | None = None
    feedback: str | None = None
    started_at: datetime = Field(default_factory=utcnow)
    completed_at: datetime | None = None


class ModelTokens(Model):
    """Tokens one model used, as the engine reported them."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost_usd: float | None = None


class Usage(Model):
    """What one invocation consumed, per model: the engine may call more than the model it was asked for."""

    models: dict[str, ModelTokens]
    turns: int | None = None
    api_ms: int | None = None

    def total(self) -> ModelTokens:
        return ModelTokens(
            input=sum(m.input for m in self.models.values()), output=sum(m.output for m in self.models.values()),
            cache_read=sum(m.cache_read for m in self.models.values()), cache_write=sum(m.cache_write for m in self.models.values()),
        )  # fmt: skip


class AgentExecution(Model):
    execution_id: int | None = None
    task_id: str
    iteration_id: int | None = None
    agent_role: AgentRole
    execution_status: RunStatus = RunStatus.RUNNING
    exit_code: int | None = None
    started_at: datetime = Field(default_factory=utcnow)
    completed_at: datetime | None = None
    output_reference: str | None = None
    tier: str | None = None
    model: str | None = None
    effort: str | None = None
    routing_reason: str | None = None
    cost_usd: float | None = None
    usage: Usage | None = None  # None: the call reported none (timed out, interrupted, failed first) or predates token tracking
    attempt: int = 1  # 2 = the one re-ask after a malformed or unverifiable reply


class VerificationResult(Model):
    verification_id: int | None = None
    task_id: str
    iteration_id: int
    check_name: str
    status: RunStatus
    exit_code: int | None = None
    output_reference: str | None = None


class Approver(Model):
    """Who made a human decision, as the operating system reports it. A record, not proof: whoever can run the CLI as this
    user can make the same call, but a decision made by something that was not a terminal says so."""

    name: str = "unknown"
    interactive: bool | None = None  # True: a person at a terminal. False: something else ran the command. None: not known.


ApprovalDecision = Literal["plan_approved", "plan_rejected", "plan_revised", "result_approved", "result_rejected"]


class Approval(Model):
    approval_id: int | None = None
    task_id: str
    decision: ApprovalDecision
    detail: str  # what was decided on: the plan version and hash, the result's iteration, or the stated reason
    approver: str
    interactive: bool | None = None
    at: datetime = Field(default_factory=utcnow)


class Transition(Model):
    task_id: str
    from_status: TaskStatus | None
    to_status: TaskStatus
    reason: str | None = None
    at: datetime = Field(default_factory=utcnow)


# ------------------------------------------------------------ agent outputs


Complexity = Literal["low", "medium", "high"]
Severity = Literal["critical", "major", "minor"]


class PlanStep(Model):
    description: str
    files: list[str] = Field(default_factory=list)
    complexity: Complexity = "medium"


class ImageNote(Model):
    """The planner's reading of one ticket image. The implementer cannot see images, so this is how what they show reaches it,
    and the human checks it against the image at the plan gate."""

    file: str = Field(min_length=1, max_length=80, description="The image's file name: the last part of its path in ticket_attachments.")
    shows: str = Field(
        min_length=10, max_length=1500,
        description="What is visible, in your own words and specific (labels, columns, values, layout) so someone who cannot see it could act on it.",
    )  # fmt: skip
    against_code: str = Field(min_length=5, max_length=800, description="Whether the code agrees with what the image shows, differs, or you cannot tell, and why.")


class Plan(Model):
    summary: str
    acceptance_criteria: list[str] = Field(min_length=1)
    relevant_modules: list[str] = Field(default_factory=list)
    steps: list[PlanStep] = Field(min_length=1)
    regression_risks: list[str] = Field(default_factory=list)
    verification_requirements: list[str] = Field(default_factory=list)
    overall_complexity: Complexity = "medium"
    image_notes: list[ImageNote] = Field(
        default_factory=list, max_length=10,
        description="Exactly one note per image listed in ticket_attachments, none if no image is listed.",
    )  # fmt: skip


_MAX_QUOTE = 300
_LINES = re.compile(r"^[1-9][0-9]*(-[1-9][0-9]*)?$")


def check_repo_path(path: str, *, allow_dir: bool = False) -> str:
    """A repository-relative path, from an agent: never absolute, never `..`, never option- or rev-like."""
    ok = (
        0 < len(path) <= 300
        and not path.startswith(("/", "-", ":", "~"))
        and "\\" not in path
        and not any(ord(c) < 32 or c == "\x7f" for c in path)
        and ".." not in path.split("/")
        and (allow_dir or not path.endswith("/"))
    )
    if not ok:
        raise ValueError(f"not a safe repository-relative path: {path!r}")
    return path


class Evidence(Model):
    """A claim's proof: where in the code (at the base commit) and the exact text found there."""

    path: str
    lines: str = Field(description="One line ('12') or an inclusive range ('12-30'), 1-based.")
    quote: str = Field(min_length=3, max_length=_MAX_QUOTE, description="Verbatim text from those lines.")

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        return check_repo_path(v)

    @field_validator("lines")
    @classmethod
    def _lines(cls, v: str) -> str:
        if not _LINES.match(v) or (("-" in v) and int(v.split("-")[0]) > int(v.split("-")[1])):
            raise ValueError("lines must look like '12' or '12-30' (1-based, start <= end)")
        return v


class Observation(Model):
    statement: str = Field(min_length=10, max_length=600)
    evidence: list[Evidence] = Field(min_length=1, max_length=5)


class Discrepancy(Model):
    """Documentation, a comment or a ticket says one thing and the code does another."""

    claim: str = Field(min_length=10, max_length=600, description="What the comment/doc/ticket asserts.")
    claim_evidence: Evidence
    actual: str = Field(min_length=10, max_length=600, description="What the code actually does.")
    actual_evidence: list[Evidence] = Field(min_length=1, max_length=5)
    relevant_to_request: bool


class ImpactArea(Model):
    area: str = Field(min_length=2, max_length=80, description="Free text: an API, a module, data, users/roles, docs, ...")
    level: Literal["none", "low", "medium", "high"]
    reason: str = Field(min_length=5, max_length=600)
    evidence: list[Evidence] = Field(default_factory=list, max_length=5)


class SecurityAssessment(Model):
    """Required for every task and every model. 'Not applicable: <why>' is an acceptable answer; an empty one is not."""

    authorization: str = Field(min_length=10, max_length=1200, description="Who may do what; can the change widen or bypass it?")
    input_handling: str = Field(min_length=10, max_length=1200, description="Untrusted input, injection, validation.")
    data_and_secrets: str = Field(min_length=10, max_length=1200, description="Data integrity, secrets, personal data, logging.")
    other_risks: str = Field(min_length=10, max_length=1200, description="Anything else: dependencies, concurrency, availability.")


class InvestigationReport(Model):
    """What the planner returns: evidence of how the code works today, impact, security, and the proposed plan."""

    current_behavior: list[Observation] = Field(min_length=1, max_length=40)
    discrepancies: list[Discrepancy] = Field(default_factory=list, max_length=20)
    impact: list[ImpactArea] = Field(min_length=1, max_length=20)
    security: SecurityAssessment
    plan: Plan
    files_in_scope: list[str] = Field(
        min_length=1,
        max_length=200,
        description="Every file you expect to create or modify, including tests and docs; 'dir/' means anything under it.",
    )

    @field_validator("files_in_scope")
    @classmethod
    def _scope(cls, v: list[str]) -> list[str]:
        for entry in v:
            check_repo_path(entry, allow_dir=True)
        return list(dict.fromkeys(v))


class ScopeRequest(Model):
    """Why a task is back at the plan gate in the middle of implementation."""

    iteration: int
    files: list[str] = Field(default_factory=list, description="Changed files the approved plan did not list.")
    reasons: list[str] = Field(default_factory=list, description="What the implementer said it needs beyond the plan.")


class ImplementationReport(Model):
    summary: str
    files_changed: list[str] = Field(default_factory=list)
    tests_added_or_updated: list[str] = Field(default_factory=list)
    docs_updated: list[str] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)
    scope_change: list[str] = Field(
        default_factory=list,
        description="Anything you found that needs changes beyond the approved plan. Do NOT make those changes: list them.",
    )


class Finding(Model):
    severity: Severity
    message: str
    file: str | None = None
    criterion: str | None = None
    expected: str | None = None
    actual: str | None = None
    suggestion: str | None = None


class CriterionAssessment(Model):
    criterion: str
    met: bool
    evidence: str


class Scores(Model):
    """Verifier's subjective 0-100 ratings; deterministic checks are scored elsewhere."""

    acceptance_criteria: float = Field(ge=0, le=100)
    regression_safety: float = Field(ge=0, le=100)
    code_quality: float = Field(ge=0, le=100)
    documentation: float = Field(ge=0, le=100)


class ReviewReport(Model):
    """Structured output of the verifier agent (AI judgement, kept separate from checks)."""

    summary: str
    criteria: list[CriterionAssessment]
    findings: list[Finding] = Field(default_factory=list)
    scores: Scores


# ---------------------------------------------------- deterministic verification


class CheckResult(Model):
    name: str
    kind: str
    command: list[str]
    required: bool = True
    status: RunStatus
    exit_code: int | None = None
    duration_seconds: float = 0.0
    output_path: str | None = None
    output_tail: str = ""


class GitSnapshot(Model):
    status: str = ""
    diff_stat: str = ""
    files_changed: list[str] = Field(default_factory=list)
    has_changes: bool = False


class VerificationReport(Model):
    checks: list[CheckResult] = Field(default_factory=list)
    git: GitSnapshot = Field(default_factory=GitSnapshot)
    review: ReviewReport | None = None
    review_error: str | None = None


# ------------------------------------------------------------------ evaluation


class FeedbackItem(Model):
    problem: str
    file: str | None = None
    criterion: str | None = None
    expected: str | None = None
    actual: str | None = None
    suggestion: str | None = None


class Feedback(Model):
    summary: str = ""
    items: list[FeedbackItem] = Field(default_factory=list)


class GateResult(Model):
    name: str
    passed: bool
    detail: str


class Evaluation(Model):
    criterion_scores: dict[str, float]
    score_sources: dict[str, Literal["deterministic", "ai"]]
    total_score: float
    gates: list[GateResult]
    critical_findings: list[Finding] = Field(default_factory=list)
    non_critical_findings: list[Finding] = Field(default_factory=list)
    feedback: Feedback = Field(default_factory=Feedback)
    recommendation: Literal["approve", "iterate"]
