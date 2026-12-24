"""Registry for storing and managing scheduled tasks."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from dataclasses import asdict, dataclass, field, fields
from typing import List, Optional

from pocket_desk_agent.app_paths import app_path, existing_app_path
from pocket_desk_agent.json_store import atomic_write_json, quarantine_corrupt_file, read_json
from pocket_desk_agent.scheduling_utils import (
    get_task_due_at,
    local_now,
    parse_iso_datetime,
)

logger = logging.getLogger(__name__)

SCHEDULER_PATH = app_path("scheduled_tasks.json")

# Repeating tasks (watchers, /repeatschedule) tolerate this many consecutive
# failed runs before being marked failed permanently. A single transient error
# (OCR hiccup, locked screen grab) must not kill a long-running watcher.
MAX_CONSECUTIVE_FAILURES = 5


@dataclass
class ScheduledTask:
    """Represents a scheduled task."""

    id: str
    user_id: int
    command: str
    execute_at: str
    status: str = "pending"
    created_at: str = field(default_factory=lambda: local_now().isoformat())
    error: Optional[str] = None
    task_type: str = "legacy"
    interval_seconds: Optional[int] = None
    repeat_until: Optional[str] = None
    next_run_at: Optional[str] = None
    run_count: int = 0
    last_run_at: Optional[str] = None
    temporary_command: bool = False
    consecutive_failures: int = 0
    metadata: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        """Convert to a JSON-serializable dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ScheduledTask":
        """Create an instance from persisted data."""
        known = {f.name for f in fields(cls)}
        return cls(**{key: value for key, value in data.items() if key in known})


class SchedulerRegistry:
    """Manages persistent storage of scheduled tasks."""

    def __init__(self) -> None:
        self.tasks: List[dict] = []
        # One-time tasks that were cut off when the bot last stopped.
        self.interrupted: List[ScheduledTask] = []
        self.load()

    def load(self) -> bool:
        """Load scheduled tasks from disk."""
        try:
            load_path = SCHEDULER_PATH
            if not load_path.exists():
                load_path = existing_app_path("scheduled_tasks.json")

            if load_path.exists():
                loaded = read_json(load_path, list)
                self.tasks = [task for task in loaded if isinstance(task, dict)]
                self._close_interrupted()
                logger.info("Loaded %s scheduled tasks", len(self.tasks))
            else:
                self.tasks = []
            return True
        except Exception as exc:
            logger.error("Failed to load scheduler registry: %s", exc, exc_info=True)
            quarantine_corrupt_file(SCHEDULER_PATH)
            self.tasks = []
            return False

    def _close_interrupted(self) -> None:
        """A one-time task that was running when the bot stopped isn't run again.

        Half of its clicks and typing may already have happened.
        """
        for task in self.tasks:
            if task.get("status") == "running" and task.get("task_type") == "system_shutdown":
                task["status"] = "completed"  # it's what stopped the bot
            elif task.get("status") == "running":
                task["status"] = "failed"
                task["error"] = "The bot stopped while this task was running."
                self.interrupted.append(ScheduledTask.from_dict(task))
        if self.interrupted:
            self.save()

    def begin_run(self, task_id: str) -> bool:
        """Claim a due task just before it runs. False when it was cancelled meanwhile."""
        for task in self.tasks:
            if task.get("id") == task_id and task.get("status") == "pending":
                if not task.get("interval_seconds"):
                    task["status"] = "running"
                    self.save()
                return True
        return False

    def save(self) -> bool:
        """Save scheduled tasks to disk atomically."""
        try:
            atomic_write_json(SCHEDULER_PATH, self.tasks)
            return True
        except Exception as exc:
            logger.error("Failed to save scheduler registry: %s", exc, exc_info=True)
            return False

    def add_task(self, task: ScheduledTask) -> None:
        """Add a new task, making its id unique if another task already uses it."""
        existing_ids = {t.get("id") for t in self.tasks}
        if task.id in existing_ids:
            task.id = f"{task.id}_{uuid.uuid4().hex[:6]}"
        task_dict = task.to_dict()
        if task_dict.get("interval_seconds") and not task_dict.get("next_run_at"):
            task_dict["next_run_at"] = task_dict["execute_at"]
        self.tasks.append(task_dict)
        if not self.save():
            self.tasks.remove(task_dict)
            raise OSError("The task couldn't be saved on the PC, so it isn't scheduled.")

    def get_pending_tasks(self) -> List[ScheduledTask]:
        """Return all pending tasks that are due right now."""
        now = local_now()
        due_tasks: List[ScheduledTask] = []
        invalid_found = False
        for task_dict in self.tasks:
            if task_dict.get("status") != "pending":
                continue

            due_at = get_task_due_at(task_dict)
            if due_at is None:
                # Left pending, an unparseable task would be re-examined (and
                # logged) on every 5-second poll forever. Fail it once instead.
                logger.error(
                    "Invalid datetime format for task %s; marking it failed",
                    task_dict.get("id", "?"),
                )
                task_dict["status"] = "failed"
                task_dict["error"] = "Invalid scheduled time; the task was skipped."
                invalid_found = True
                continue

            if due_at <= now:
                due_tasks.append(ScheduledTask.from_dict(task_dict))

        if invalid_found:
            self.save()

        due_tasks.sort(
            key=lambda task: parse_iso_datetime(task.next_run_at or task.execute_at)
            or now,
        )
        return due_tasks

    def get_all_pending(self) -> List[dict]:
        """Return all pending tasks, including future runs."""
        pending = [task for task in self.tasks if task.get("status") == "pending"]
        pending.sort(key=lambda task: get_task_due_at(task) or local_now())
        return pending

    def update_task_status(self, task_id: str, status: str, error: str | None = None) -> bool:
        """Update the status of a task."""
        for task_dict in self.tasks:
            if task_dict.get("id") != task_id:
                continue
            task_dict["status"] = status
            if error:
                task_dict["error"] = error
            elif "error" in task_dict:
                task_dict["error"] = None
            return self.save()
        return False

    def update_task_metadata(self, task_id: str, metadata: dict) -> bool:
        """Replace the stored metadata for one task."""
        for task_dict in self.tasks:
            if task_dict.get("id") != task_id:
                continue
            task_dict["metadata"] = dict(metadata)
            return self.save()
        return False

    def finalize_task_run(
        self,
        task_id: str,
        *,
        success: bool,
        error: str | None = None,
        executed_at: dt.datetime | None = None,
    ) -> Optional[ScheduledTask]:
        """Persist the outcome of a task run and schedule the next run when needed."""
        executed = executed_at or local_now()
        for task_dict in self.tasks:
            if task_dict.get("id") != task_id:
                continue

            task_dict["last_run_at"] = executed.isoformat()
            task_dict["run_count"] = int(task_dict.get("run_count", 0)) + 1

            if success:
                task_dict["error"] = None
                task_dict["consecutive_failures"] = 0
            else:
                task_dict["error"] = error or task_dict.get("error")
                task_dict["consecutive_failures"] = (
                    int(task_dict.get("consecutive_failures", 0)) + 1
                )

            interval_seconds = task_dict.get("interval_seconds")
            repeat_until = parse_iso_datetime(str(task_dict.get("repeat_until") or ""))
            failures = int(task_dict.get("consecutive_failures", 0))

            # Repeating tasks keep running through transient failures; they
            # only stop when past repeat_until or too many failures in a row.
            if (
                interval_seconds
                and repeat_until
                and failures < MAX_CONSECUTIVE_FAILURES
            ):
                # Counted from when this run was due, so the time a run takes
                # doesn't push every later one back.
                step = dt.timedelta(seconds=max(1, int(interval_seconds)))
                due = parse_iso_datetime(str(task_dict.get("next_run_at") or "")) or executed
                next_run_at = due + step if due <= executed else executed + step
                if next_run_at <= executed:
                    next_run_at += step * ((executed - next_run_at) // step + 1)
                if next_run_at <= repeat_until:
                    task_dict["next_run_at"] = next_run_at.isoformat()
                    task_dict["status"] = "pending"
                else:
                    task_dict["next_run_at"] = None
                    task_dict["status"] = "completed" if success else "failed"
            else:
                task_dict["next_run_at"] = None
                task_dict["status"] = "completed" if success else "failed"

            self.save()
            return ScheduledTask.from_dict(task_dict)

        return None

    def delete_task(self, task_id: str) -> bool:
        """Delete a task by ID."""
        return self.pop_task(task_id) is not None

    def pop_task(self, task_id: str) -> Optional[ScheduledTask]:
        """Delete and return a task by ID."""
        for index, task_dict in enumerate(self.tasks):
            if task_dict.get("id") != task_id:
                continue

            removed = ScheduledTask.from_dict(task_dict)
            del self.tasks[index]
            self.save()
            return removed

        return None

    def cleanup_old_tasks(self, days: int = 7) -> int:
        """Remove completed or failed tasks older than ``days``."""
        cutoff = local_now() - dt.timedelta(days=days)
        before = len(self.tasks)
        kept: list[dict] = []

        for task_dict in self.tasks:
            if task_dict.get("status", "pending") == "pending":
                kept.append(task_dict)
                continue

            created_at = parse_iso_datetime(str(task_dict.get("created_at") or ""))
            if created_at is None or created_at >= cutoff:
                kept.append(task_dict)

        removed = before - len(kept)
        if removed:
            self.tasks = kept
            self.save()
            logger.info("Cleaned up %s old task(s) older than %s days", removed, days)
        return removed


_scheduler_registry: Optional[SchedulerRegistry] = None


def get_scheduler_registry() -> SchedulerRegistry:
    """Return the shared scheduler registry instance."""
    global _scheduler_registry
    if _scheduler_registry is None:
        _scheduler_registry = SchedulerRegistry()
    return _scheduler_registry
