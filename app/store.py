"""Keeps tasks in memory and saves each one as a JSON file, so they survive restarts."""

from __future__ import annotations

import logging
import os
from pathlib import Path

from .models import FINISHED, Task, TaskEvent, TaskStatus, utcnow

log = logging.getLogger(__name__)

MAX_EVENTS = 400


class TaskStore:
    def __init__(self, data_dir: Path) -> None:
        self._dir = data_dir / "tasks"
        self._dir.mkdir(parents=True, exist_ok=True)
        self._tasks: dict[str, Task] = {}
        self._load()

    def _load(self) -> None:
        for path in self._dir.glob("*.json"):
            try:
                task = Task.model_validate_json(path.read_text(encoding="utf-8"))
            except Exception:
                log.exception("Skipping unreadable task file %s", path)
                continue
            if task.status not in FINISHED:
                # The process that ran it is gone.
                task.status = TaskStatus.failed
                task.error = "The server restarted before this task finished."
                task.finished_at = utcnow()
                self._tasks[task.id] = task
                self.save(task)
            else:
                self._tasks[task.id] = task
        log.info("Loaded %d task(s) from %s", len(self._tasks), self._dir)

    def save(self, task: Task) -> None:
        path = self._dir / f"{task.id}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(task.model_dump_json(), encoding="utf-8")
        os.replace(tmp, path)

    def add(self, task: Task) -> None:
        self._tasks[task.id] = task
        self.save(task)

    def get(self, task_id: str) -> Task | None:
        return self._tasks.get(task_id)

    def list(self, limit: int = 50) -> list[Task]:
        tasks = sorted(self._tasks.values(), key=lambda t: t.created_at, reverse=True)
        return tasks[:limit]

    def active_in_workspace(self, workspace: str) -> Task | None:
        for task in self._tasks.values():
            if task.workspace == workspace and not task.finished:
                return task
        return None

    def add_event(self, task: Task, event: TaskEvent) -> None:
        task.events.append(event)
        if len(task.events) > MAX_EVENTS:
            # Keep the first few (how it started) and the most recent ones.
            del task.events[20]
            task.events_dropped += 1
        self.save(task)
