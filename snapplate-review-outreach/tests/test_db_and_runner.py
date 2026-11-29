"""Unit tests for PostgreSQL repository SQL, 30-day cooldown logic, locking, and runner."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from review_nudge.config import AgentConfig
from review_nudge.db import ReviewNudgeRepository
from review_nudge.runner import LockUnavailableError, ProcessLock, run_once


class FakeCursor:
    def __init__(self, conn: "FakeConnection") -> None:
        self._conn = conn
        self._results: list[tuple[Any, ...]] = []

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self._conn.executed.append((sql, params))
        if self._conn.queued_results:
            self._results = list(self._conn.queued_results.pop(0))
        else:
            self._results = []

    def executemany(self, sql: str, seq_of_params: Any) -> None:
        self._conn.executed_many.append((sql, list(seq_of_params)))

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._results)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._results[0] if self._results else None


class FakeConnection:
    def __init__(self, queued_results: list[list[tuple[Any, ...]]] | None = None) -> None:
        self.queued_results = list(queued_results or [])
        self.executed: list[tuple[str, Any]] = []
        self.executed_many: list[tuple[str, list[Any]]] = []
        self.commits = 0
        self.closed = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def close(self) -> None:
        self.closed = True


def _make_config(tmp_path: Path, **overrides: str) -> AgentConfig:
    env = {
        "PGHOST": "localhost",
        "PGPASSWORD": "test",
        "LOCK_FILE_PATH": str(tmp_path / "agent.lock"),
        **overrides,
    }
    return AgentConfig.from_env(environ=env)


def test_find_eligible_customers_builds_24h_and_30d_filters(tmp_path: Path) -> None:
    conn = FakeConnection(queued_results=[[(10,), (22,)]])
    repo = ReviewNudgeRepository(conn)
    cfg = _make_config(
        tmp_path,
        LOOKBACK_HOURS="25",
        COOLDOWN_DAYS="30",
        MIN_LIFETIME_ENTRIES="3",
        EXCLUDE_CUSTOMER_IDS="99,100",
        MAX_QUEUED_PER_RUN="50",
    )

    ids = repo.find_eligible_customers(cfg, limit=20)
    assert ids == [10, 22]

    sql, params = conn.executed[0]
    assert "FROM food_entries" in sql
    assert "SELECT food_entry_customer_id AS customer_id" in sql
    assert "created_at >= NOW() - make_interval(hours => %s)" in sql
    assert "lifetime_activity" in sql
    assert "s.state = 'idle'" in sql
    assert "s.cooldown_until IS NULL OR s.cooldown_until <= NOW()" in sql
    assert "s.last_prompted_at <= NOW() - make_interval(days => %s)" in sql
    assert "NOT (c.customer_id = ANY(%s))" in sql
    assert params == [25, 1, 3, 30, [99, 100], 20]


def test_run_once_dry_run_makes_zero_writes_or_commits(tmp_path: Path) -> None:
    conn = FakeConnection(
        queued_results=[
            [(5,)],          # expire_stale_pending (SELECT only)
            [(10,), (11,)],  # find_eligible_customers
        ]
    )
    repo = ReviewNudgeRepository(conn)
    cfg = _make_config(tmp_path)

    summary = run_once(cfg, repo, dry_run=True)

    assert summary.dry_run is True
    assert summary.expired_count == 1
    assert summary.eligible_count == 2
    assert summary.queued_count == 2
    assert summary.eligible_customer_ids == [10, 11]
    assert conn.commits == 0
    assert conn.executed_many == []
    # Ensure no UPDATE/INSERT ran during dry-run
    for sql, _ in conn.executed:
        assert "UPDATE" not in sql.upper()
        assert "INSERT" not in sql.upper()


def test_run_once_live_expires_queues_and_respects_conflict_filter(tmp_path: Path) -> None:
    # Suppose customer 10 succeeds on upsert, while customer 11 raced with an opt-out
    # (so RETURNING returns nothing for 11). Only 10 should get a 'queued' event.
    conn = FakeConnection(
        queued_results=[
            [(3,), (4,)],  # expire_stale_pending RETURNING
            [(10,), (11,)],  # find_eligible_customers
            [(10,)],       # queue_customers RETURNING for 10
            [],            # queue_customers RETURNING for 11 (skipped by WHERE guard)
        ]
    )
    repo = ReviewNudgeRepository(conn)
    cfg = _make_config(tmp_path)

    summary = run_once(cfg, repo, dry_run=False)

    assert summary.dry_run is False
    assert summary.expired_count == 2
    assert summary.eligible_count == 2
    assert summary.queued_count == 1
    assert summary.eligible_customer_ids == [10]
    assert conn.commits == 2
    assert len(conn.executed_many) == 2
    expired_sql, expired_rows = conn.executed_many[0]
    queued_sql, queued_rows = conn.executed_many[1]
    assert "'expired'" in expired_sql
    assert [r[0] for r in expired_rows] == [3, 4]
    assert "'queued'" in queued_sql
    assert [r[0] for r in queued_rows] == [10]


def test_process_lock_prevents_concurrent_runs(tmp_path: Path) -> None:
    lock_path = tmp_path / "run.lock"
    with ProcessLock(lock_path):
        with pytest.raises(LockUnavailableError):
            with ProcessLock(lock_path):
                pass
    # Lock released cleanly afterward
    with ProcessLock(lock_path):
        pass


def test_mark_reviewed_opt_out_and_expire_all() -> None:
    conn = FakeConnection(queued_results=[[], [], [], [], [(7,), (8,)]])
    repo = ReviewNudgeRepository(conn)

    repo.mark_reviewed(42, source="manual_cli")
    repo.mark_opt_out(43, reason="manual_cli")
    expired_count = repo.expire_all_pending(uuid.uuid4())

    assert expired_count == 2
    assert conn.commits == 3
    assert "state = 'reviewed'" in conn.executed[0][0]
    assert "state = 'opted_out'" in conn.executed[2][0]
    assert "WHERE state = 'pending'" in conn.executed[4][0]


def test_run_once_with_custom_lock_context(tmp_path: Path) -> None:
    conn = FakeConnection(queued_results=[[], []])
    repo = ReviewNudgeRepository(conn)
    cfg = _make_config(tmp_path)

    summary = run_once(cfg, repo, dry_run=False, lock=nullcontext())
    assert summary.expired_count == 0
    assert summary.queued_count == 0
