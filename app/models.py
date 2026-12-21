"""Request and response models."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field

WORKSPACE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
MAX_PROMPT_CHARS = 20_000


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TaskStatus(str, Enum):
    queued = "queued"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"
    cancelled = "cancelled"


FINISHED = {TaskStatus.succeeded, TaskStatus.failed, TaskStatus.cancelled}


class TaskEvent(BaseModel):
    time: datetime = Field(default_factory=utcnow)
    type: Literal["system", "text", "tool_use", "tool_result", "error"]
    text: str
    is_error: bool = False


class Task(BaseModel):
    id: str
    prompt: str
    workspace: str
    status: TaskStatus = TaskStatus.queued
    parent_id: str | None = None
    model: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    session_id: str | None = None
    result: str | None = None
    error: str | None = None
    num_turns: int | None = None
    duration_ms: int | None = None
    events: list[TaskEvent] = Field(default_factory=list)
    events_dropped: int = 0

    @property
    def finished(self) -> bool:
        return self.status in FINISHED


class TaskSummary(BaseModel):
    id: str
    status: TaskStatus
    prompt: str
    workspace: str
    parent_id: str | None
    created_at: datetime
    finished_at: datetime | None

    @classmethod
    def of(cls, task: Task) -> "TaskSummary":
        prompt = task.prompt if len(task.prompt) <= 120 else task.prompt[:117] + "..."
        return cls(
            id=task.id,
            status=task.status,
            prompt=prompt,
            workspace=task.workspace,
            parent_id=task.parent_id,
            created_at=task.created_at,
            finished_at=task.finished_at,
        )


class TaskCreate(BaseModel):
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS, description="What Claude should do.")
    workspace: str | None = Field(
        default=None,
        pattern=WORKSPACE_PATTERN,
        description="Folder to work in. Reuse a name to keep working on the same files; "
        "leave empty to get a fresh folder named after the task.",
    )


class TaskReply(BaseModel):
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS, description="Your follow-up message.")


class WorkspaceFile(BaseModel):
    path: str
    size: int
    modified: datetime
