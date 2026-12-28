"""Pydantic models: persisted records, agent output schemas, evaluation results."""

from __future__ import annotations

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


class VerificationResult(Model):
    verification_id: int | None = None
    task_id: str
    iteration_id: int
    check_name: str
    status: RunStatus
    exit_code: int | None = None
    output_reference: str | None = None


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


class Plan(Model):
    summary: str
    acceptance_criteria: list[str] = Field(min_length=1)
    relevant_modules: list[str] = Field(default_factory=list)
    steps: list[PlanStep] = Field(min_length=1)
    regression_risks: list[str] = Field(default_factory=list)
    verification_requirements: list[str] = Field(default_factory=list)
    overall_complexity: Complexity = "medium"


class ImplementationReport(Model):
    summary: str
    files_changed: list[str] = Field(default_factory=list)
    tests_added_or_updated: list[str] = Field(default_factory=list)
    docs_updated: list[str] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)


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
