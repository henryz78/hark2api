"""Small persistent store for locally queued Hark image jobs.

Finished tasks are pruned by age and count whenever a task is created, so the
JSON file (rewritten on every update) stays small. Active tasks are never
pruned.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any


ACTIVE_STATUSES = frozenset({"queued", "processing"})


class TaskStore:
    def __init__(self, path: str, retention_seconds: float = 0, max_records: int = 0):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.retention_seconds = max(0.0, float(retention_seconds))
        self.max_records = max(0, int(max_records))
        self.tasks: dict[str, dict[str, Any]] = self._read()
        changed = False
        for task in self.tasks.values():
            if task.get("status") in ACTIVE_STATUSES:
                task.update(
                    status="failed",
                    progress=None,
                    progress_known=False,
                    phase="失败",
                    error="worker interrupted by service restart",
                )
                task["updated_at"] = int(time.time())
                changed = True
        if self._prune() or changed:
            self._write()

    def _read(self) -> dict[str, dict[str, Any]]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".tasks.", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.tasks, handle, ensure_ascii=False, indent=2)
            os.replace(temporary, self.path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def create(self, kind: str, prompt: str, **fields: Any) -> dict[str, Any]:
        now = int(time.time())
        task = {
            "id": "task_" + uuid.uuid4().hex[:20],
            "object": "image.task",
            "kind": kind,
            "prompt": prompt,
            "status": "queued",
            "progress": None,
            "progress_known": False,
            "phase": "排队中",
            "created_at": now,
            "updated_at": now,
            "result": None,
            "error": None,
            "usage_status": "idle",
            **fields,
        }
        with self.lock:
            self._prune()
            self.tasks[task["id"]] = task
            self._write()
        return dict(task)

    def update(self, task_id: str, **fields: Any) -> dict[str, Any] | None:
        with self.lock:
            task = self.tasks.get(task_id)
            if task is None:
                return None
            task.update(fields, updated_at=int(time.time()))
            self._write()
            return dict(task)

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self.lock:
            task = self.tasks.get(task_id)
            return dict(task) if task else None

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.lock:
            tasks = sorted(self.tasks.values(), key=lambda item: item.get("created_at", 0), reverse=True)
            return [dict(task) for task in tasks[:limit]]

    def remove(self, task_id: str) -> bool:
        with self.lock:
            if task_id not in self.tasks:
                return False
            del self.tasks[task_id]
            self._write()
            return True

    def find(self, **fields: Any) -> dict[str, Any] | None:
        """Return the newest task whose fields all match."""
        with self.lock:
            matches = [
                task for task in self.tasks.values()
                if all(task.get(key) == value for key, value in fields.items())
            ]
            if not matches:
                return None
            return dict(max(matches, key=lambda item: item.get("created_at", 0)))

    def count_active(self, kind: str | None = None) -> int:
        with self.lock:
            return sum(
                task.get("status") in ACTIVE_STATUSES
                and (kind is None or task.get("kind") == kind)
                for task in self.tasks.values()
            )

    def clear_finished(self) -> int:
        with self.lock:
            finished = [task_id for task_id, task in self.tasks.items() if task.get("status") not in ACTIVE_STATUSES]
            for task_id in finished:
                del self.tasks[task_id]
            if finished:
                self._write()
            return len(finished)

    def prune(self) -> int:
        with self.lock:
            removed = self._prune()
            if removed:
                self._write()
            return removed

    def _prune(self) -> int:
        """Drop expired and surplus finished tasks; the caller writes the file."""
        def stamp(task: dict[str, Any]) -> float:
            return task.get("updated_at") or task.get("created_at") or 0

        finished = sorted(
            (task_id for task_id, task in self.tasks.items() if task.get("status") not in ACTIVE_STATUSES),
            key=lambda task_id: stamp(self.tasks[task_id]),
        )
        doomed: set[str] = set()
        if self.retention_seconds:
            cutoff = time.time() - self.retention_seconds
            doomed.update(task_id for task_id in finished if stamp(self.tasks[task_id]) < cutoff)
        if self.max_records:
            survivors = [task_id for task_id in finished if task_id not in doomed]
            doomed.update(survivors[:max(0, len(survivors) - self.max_records)])
        for task_id in doomed:
            del self.tasks[task_id]
        return len(doomed)
