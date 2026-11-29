"""Main 24-hour runner with non-overlapping process lock and structured JSON logging."""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, TextIO

from review_nudge.config import AgentConfig
from review_nudge.db import ReviewNudgeRepository

logger = logging.getLogger("review_nudge")


class LockUnavailableError(RuntimeError):
    """Raised when another instance of the review nudge agent holds the run lock."""


class ProcessLock(AbstractContextManager["ProcessLock"]):
    """Cross-platform advisory file lock (flock on Linux/POSIX, exclusive file fallback on Windows)."""

    def __init__(self, lock_path: str | Path) -> None:
        self._path = Path(lock_path)
        self._handle: TextIO | None = None

    def __enter__(self) -> "ProcessLock":
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            import fcntl

            handle = self._path.open("a+", encoding="utf-8")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                handle.close()
                raise LockUnavailableError(
                    f"Another review-nudge process holds lock {self._path}"
                ) from exc
            handle.seek(0)
            handle.truncate()
            handle.write(f"{os.getpid()}\n")
            handle.flush()
            self._handle = handle
        else:
            # Windows dev/test fallback using atomic O_CREAT | O_EXCL
            try:
                fd = os.open(str(self._path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            except FileExistsError as exc:
                raise LockUnavailableError(
                    f"Another review-nudge process holds lock {self._path}"
                ) from exc
            handle = os.fdopen(fd, "w", encoding="utf-8")
            handle.write(f"{os.getpid()}\n")
            handle.flush()
            self._handle = handle
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._handle is not None:
            try:
                if os.name == "posix":
                    import fcntl

                    fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            finally:
                self._handle.close()
                self._handle = None
                if os.name != "posix":
                    try:
                        self._path.unlink(missing_ok=True)
                    except OSError:
                        pass


@dataclass(frozen=True)
class RunSummary:
    """Structured summary emitted at the end of each 24-hour scan."""

    run_id: str
    dry_run: bool
    lookback_hours: int
    cooldown_days: int
    pending_ttl_days: int
    expired_count: int
    eligible_count: int
    queued_count: int
    eligible_customer_ids: list[int]
    duration_ms: int

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


def run_once(
    config: AgentConfig,
    repo: ReviewNudgeRepository,
    *,
    dry_run: bool = False,
    limit: int | None = None,
    lock: AbstractContextManager[Any] | None = None,
) -> RunSummary:
    """Execute one complete 24-hour expire-and-queue scan."""
    run_id = uuid.uuid4()
    started = time.monotonic()
    active_lock = lock if lock is not None else ProcessLock(config.lock_file_path)

    with active_lock:
        expired_ids = repo.expire_stale_pending(run_id, dry_run=dry_run)
        eligible_ids = repo.find_eligible_customers(config, limit=limit)
        queued_ids = repo.queue_customers(
            eligible_ids,
            run_id=run_id,
            cooldown_days=config.cooldown_days,
            pending_ttl_days=config.pending_ttl_days,
            dry_run=dry_run,
        )

    duration_ms = int((time.monotonic() - started) * 1000)
    summary = RunSummary(
        run_id=str(run_id),
        dry_run=dry_run,
        lookback_hours=config.lookback_hours,
        cooldown_days=config.cooldown_days,
        pending_ttl_days=config.pending_ttl_days,
        expired_count=len(expired_ids),
        eligible_count=len(eligible_ids),
        queued_count=len(queued_ids),
        eligible_customer_ids=queued_ids,
        duration_ms=duration_ms,
    )
    logger.info(summary.to_json())
    return summary
