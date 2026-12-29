"""Per-project SQLite persistence. Large logs/reports stay on disk; rows keep references."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from auto_mate.errors import NotFoundError
from auto_mate.models import (
    AgentExecution,
    AgentRole,
    Approval,
    Iteration,
    RunStatus,
    Task,
    TaskStatus,
    Transition,
    VerificationResult,
    utcnow,
)
from auto_mate.state import check_transition

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    repository_path TEXT NOT NULL,
    task_description TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL,
    status TEXT NOT NULL,
    current_iteration INTEGER NOT NULL,
    maximum_iterations INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    final_result TEXT,
    base_sha TEXT, branch TEXT, worktree_path TEXT,
    failure_class TEXT, failure_reason TEXT,
    approval_status TEXT NOT NULL,
    committed_sha TEXT, pinned_model TEXT, pinned_effort TEXT, pid INTEGER, ticket_id TEXT,
    plan_version INTEGER, plan_hash TEXT, plan_approved_at TEXT
);
CREATE TABLE IF NOT EXISTS iterations (
    iteration_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    iteration_number INTEGER NOT NULL,
    implementation_status TEXT NOT NULL,
    verification_status TEXT NOT NULL,
    evaluation_score REAL,
    feedback TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE (task_id, iteration_number)
);
CREATE TABLE IF NOT EXISTS agent_executions (
    execution_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    iteration_id INTEGER REFERENCES iterations(iteration_id),
    agent_role TEXT NOT NULL,
    execution_status TEXT NOT NULL,
    exit_code INTEGER,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    output_reference TEXT,
    tier TEXT, model TEXT, effort TEXT, routing_reason TEXT, cost_usd REAL,
    usage TEXT, attempt INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS verification_results (
    verification_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    iteration_id INTEGER NOT NULL REFERENCES iterations(iteration_id),
    check_name TEXT NOT NULL,
    status TEXT NOT NULL,
    exit_code INTEGER,
    output_reference TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    decision TEXT NOT NULL,
    detail TEXT NOT NULL,
    approver TEXT NOT NULL,
    interactive INTEGER,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    from_status TEXT,
    to_status TEXT NOT NULL,
    reason TEXT,
    at TEXT NOT NULL
);
"""

_JSON_TASK_FIELDS = ("acceptance_criteria", "final_result")
# Columns added after the first release: new databases get them from SCHEMA, older ones by _migrate (additive only).
_ADDED_COLUMNS = {
    "tasks": {"ticket_id": "TEXT", "plan_version": "INTEGER", "plan_hash": "TEXT", "plan_approved_at": "TEXT"},
    "agent_executions": {"usage": "TEXT", "attempt": "INTEGER NOT NULL DEFAULT 1"},
}
M = TypeVar("M", bound=BaseModel)


def _encode(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, BaseModel):
        return json.dumps(value.model_dump(mode="json"))
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _row_values(model: BaseModel, skip: Iterable[str] = ()) -> dict[str, Any]:
    skipped = set(skip)
    return {k: _encode(getattr(model, k)) for k in type(model).model_fields if k not in skipped}


def _decode(model_cls: type[M], row: sqlite3.Row, json_fields: tuple[str, ...] = ()) -> M:
    data = dict(row)
    for key in json_fields:
        if data.get(key) is not None:
            data[key] = json.loads(data[key])
    return model_cls.model_validate(data)


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")  # concurrent tasks write the same project DB
        self._db.execute("PRAGMA busy_timeout=30000")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Databases created before a column existed get it added (additive only; never drops or rewrites data)."""
        for table, added in _ADDED_COLUMNS.items():
            columns = {row["name"] for row in self._db.execute(f"PRAGMA table_info({table})")}
            for name, sql_type in added.items():
                if name not in columns:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def _insert(self, table: str, values: dict[str, Any]) -> int:
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        cur = self._db.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(values.values()))
        return cur.lastrowid or 0

    def _update(self, table: str, key: str, key_value: Any, fields: dict[str, Any], model: type[BaseModel]) -> None:
        unknown = set(fields) - set(model.model_fields)
        if unknown:
            raise ValueError(f"unknown {table} fields: {sorted(unknown)}")
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._db.execute(
            f"UPDATE {table} SET {sets} WHERE {key} = ?",
            [*(_encode(v) for v in fields.values()), key_value],
        )

    # ------------------------------------------------------------------ tasks

    def create_task(self, task: Task) -> None:
        with self.transaction():
            self._insert("tasks", _row_values(task))
            self._insert(
                "transitions",
                {"task_id": task.task_id, "from_status": None, "to_status": task.status.value,
                 "reason": "created", "at": utcnow().isoformat()},
            )  # fmt: skip

    def get_task(self, task_id: str) -> Task:
        row = self._db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"no task {task_id!r} in this project")
        return _decode(Task, row, _JSON_TASK_FIELDS)

    def list_tasks(self, statuses: Iterable[TaskStatus] | None = None, limit: int | None = None) -> list[Task]:
        sql = "SELECT * FROM tasks"
        params: list[Any] = []
        if statuses is not None:
            wanted = [s.value for s in statuses]
            sql += f" WHERE status IN ({', '.join('?' for _ in wanted)})"
            params = wanted
        sql += " ORDER BY created_at DESC, task_id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [_decode(Task, r, _JSON_TASK_FIELDS) for r in self._db.execute(sql, params)]

    def tasks_for_ticket(self, ticket_id: str) -> list[Task]:
        rows = self._db.execute("SELECT * FROM tasks WHERE ticket_id = ? ORDER BY created_at, task_id", (ticket_id,))
        return [_decode(Task, r, _JSON_TASK_FIELDS) for r in rows]

    def update_task(self, task_id: str, **fields: Any) -> Task:
        self._update("tasks", "task_id", task_id, {**fields, "updated_at": utcnow()}, Task)
        return self.get_task(task_id)

    def transition(
        self, task_id: str, target: TaskStatus, reason: str | None = None, *, recovery: bool = False, **fields: Any
    ) -> Task:
        """Atomically validate and persist a state change plus any accompanying task fields."""
        with self.transaction():
            current = self.get_task(task_id).status
            check_transition(current, target, recovery=recovery)
            now = utcnow()
            self._update("tasks", "task_id", task_id, {**fields, "status": target, "updated_at": now}, Task)
            self._insert(
                "transitions",
                {"task_id": task_id, "from_status": current.value, "to_status": target.value,
                 "reason": reason, "at": now.isoformat()},
            )  # fmt: skip
        log.info("%s -> %s%s", current.value, target.value, f" ({reason})" if reason else "", extra={"task_id": task_id})
        return self.get_task(task_id)

    def transitions(self, task_id: str) -> list[Transition]:
        rows = self._db.execute(
            "SELECT task_id, from_status, to_status, reason, at FROM transitions WHERE task_id = ? ORDER BY id",
            (task_id,),
        )
        return [Transition.model_validate(dict(r)) for r in rows]

    # ------------------------------------------------------------- iterations

    def create_iteration(self, iteration: Iteration) -> Iteration:
        new_id = self._insert("iterations", _row_values(iteration, skip=("iteration_id",)))
        return iteration.model_copy(update={"iteration_id": new_id})

    def update_iteration(self, iteration_id: int, **fields: Any) -> None:
        self._update("iterations", "iteration_id", iteration_id, fields, Iteration)

    def list_iterations(self, task_id: str) -> list[Iteration]:
        rows = self._db.execute(
            "SELECT * FROM iterations WHERE task_id = ? ORDER BY iteration_number", (task_id,)
        )
        return [_decode(Iteration, r) for r in rows]

    # ------------------------------------------------------------- executions

    def create_execution(self, execution: AgentExecution) -> AgentExecution:
        new_id = self._insert("agent_executions", _row_values(execution, skip=("execution_id",)))
        return execution.model_copy(update={"execution_id": new_id})

    def update_execution(self, execution_id: int, **fields: Any) -> None:
        self._update("agent_executions", "execution_id", execution_id, fields, AgentExecution)

    def list_executions(self, task_id: str, role: AgentRole | None = None) -> list[AgentExecution]:
        sql, params = "SELECT * FROM agent_executions WHERE task_id = ?", [task_id]
        if role is not None:
            sql += " AND agent_role = ?"
            params.append(role.value)
        return [_decode(AgentExecution, r, ("usage",)) for r in self._db.execute(sql + " ORDER BY execution_id", params)]

    def interrupt_running_executions(self, task_id: str) -> int:
        """Mark executions still RUNNING as INTERRUPTED (their process is gone). Returns how many."""
        cur = self._db.execute(
            "UPDATE agent_executions SET execution_status = ?, completed_at = ? "
            "WHERE task_id = ? AND execution_status = ?",
            (RunStatus.INTERRUPTED.value, utcnow().isoformat(), task_id, RunStatus.RUNNING.value),
        )
        return cur.rowcount

    def task_cost(self, task_id: str) -> float:
        row = self._db.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM agent_executions WHERE task_id = ?", (task_id,)
        ).fetchone()
        return float(row[0])

    # -------------------------------------------------------------- approvals

    def add_approval(self, approval: Approval) -> None:
        self._insert("approvals", _row_values(approval, skip=("approval_id",)))

    def list_approvals(self, task_id: str) -> list[Approval]:
        return [_decode(Approval, r) for r in self._db.execute("SELECT * FROM approvals WHERE task_id = ? ORDER BY approval_id", (task_id,))]

    # ----------------------------------------------------------- verification

    def add_verification(self, result: VerificationResult) -> VerificationResult:
        new_id = self._insert("verification_results", _row_values(result, skip=("verification_id",)))
        return result.model_copy(update={"verification_id": new_id})

    def delete_verifications(self, iteration_id: int) -> None:
        """Used when an iteration's verification is re-run after recovery, so rows are not duplicated."""
        self._db.execute("DELETE FROM verification_results WHERE iteration_id = ?", (iteration_id,))

    def list_verifications(self, task_id: str, iteration_id: int | None = None) -> list[VerificationResult]:
        sql = "SELECT * FROM verification_results WHERE task_id = ?"
        params: list[Any] = [task_id]
        if iteration_id is not None:
            sql += " AND iteration_id = ?"
            params.append(iteration_id)
        return [_decode(VerificationResult, r) for r in self._db.execute(sql + " ORDER BY verification_id", params)]
