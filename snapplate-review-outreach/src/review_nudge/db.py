"""PostgreSQL repository for the SnapPlate review nudge agent."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from review_nudge.config import AgentConfig, validate_sql_identifier


@dataclass(frozen=True)
class StatusSummary:
    """Aggregate counts across review_nudge_status and recent review_nudge_events."""

    days: int
    counts_by_state: dict[str, int]
    events_in_window: dict[str, int]
    active_pending_count: int


def connect_postgres(config: AgentConfig) -> Any:
    """Open a PostgreSQL connection using psycopg when available, else system `psql`."""
    if config.db_driver != "psql":
        try:
            import psycopg  # type: ignore[import-not-found]
        except ImportError:
            if config.db_driver == "psycopg":
                raise
        else:
            password = config.resolve_db_password()
            return psycopg.connect(
                host=config.pg_host,
                port=config.pg_port,
                dbname=config.pg_database,
                user=config.pg_user,
                password=password,
                sslmode=config.pg_sslmode,
                connect_timeout=10,
            )

    from review_nudge.psql_adapter import PsqlConnection

    return PsqlConnection(config)


class ReviewNudgeRepository:
    """Encapsulates all SQL operations for the bastion review nudge agent."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def expire_stale_pending(self, run_id: UUID, *, dry_run: bool = False) -> list[int]:
        """Move expired 'pending' rows back to 'idle' and log 'expired' events."""
        if dry_run:
            with self._conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT customer_id
                    FROM review_nudge_status
                    WHERE state = 'pending'
                      AND eligible_until IS NOT NULL
                      AND eligible_until < NOW()
                    ORDER BY customer_id ASC
                    """
                )
                return [int(row[0]) for row in cur.fetchall()]

        with self._conn.cursor() as cur:
            cur.execute(
                """
                UPDATE review_nudge_status
                SET state = 'idle',
                    eligible_until = NULL,
                    updated_at = NOW()
                WHERE state = 'pending'
                  AND eligible_until IS NOT NULL
                  AND eligible_until < NOW()
                RETURNING customer_id
                """
            )
            expired_ids = [int(row[0]) for row in cur.fetchall()]
            if expired_ids:
                cur.executemany(
                    """
                    INSERT INTO review_nudge_events (customer_id, run_id, event_type)
                    VALUES (%s, %s, 'expired')
                    """,
                    [(cid, str(run_id)) for cid in expired_ids],
                )
        self._conn.commit()
        return expired_ids

    def find_eligible_customers(
        self,
        config: AgentConfig,
        *,
        limit: int | None = None,
    ) -> list[int]:
        """Find customer IDs who logged food recently and pass all cooldown/review rules."""
        table = validate_sql_identifier(config.food_entries_table, "food_entries_table")
        cust_col = validate_sql_identifier(
            config.food_entries_customer_id_col, "food_entries_customer_id_col"
        )
        ts_col = validate_sql_identifier(
            config.food_entries_timestamp_col, "food_entries_timestamp_col"
        )
        effective_limit = config.max_queued_per_run if limit is None else min(limit, config.max_queued_per_run)

        params: list[Any] = [config.lookback_hours, config.min_entries_in_window]
        lifetime_cte = ""
        lifetime_join = ""
        if config.min_lifetime_entries > 1:
            lifetime_cte = f""",
            lifetime_activity AS (
                SELECT fe.{cust_col} AS customer_id
                FROM {table} fe
                WHERE fe.{cust_col} IN (SELECT customer_id FROM recent_activity)
                GROUP BY fe.{cust_col}
                HAVING COUNT(*) >= %s
            )"""
            lifetime_join = "INNER JOIN lifetime_activity la ON la.customer_id = c.customer_id"
            params.append(config.min_lifetime_entries)

        exclude_clause = ""
        params.append(config.cooldown_days)
        if config.exclude_customer_ids:
            exclude_clause = "AND NOT (c.customer_id = ANY(%s))"
            params.append(list(config.exclude_customer_ids))

        params.append(effective_limit)

        query = f"""
            WITH recent_activity AS (
                SELECT {cust_col} AS customer_id
                FROM {table}
                WHERE {ts_col} >= NOW() - make_interval(hours => %s)
                GROUP BY {cust_col}
                HAVING COUNT(*) >= %s
            ){lifetime_cte}
            SELECT c.customer_id
            FROM customers c
            INNER JOIN recent_activity ra ON ra.customer_id = c.customer_id
            {lifetime_join}
            LEFT JOIN review_nudge_status s ON s.customer_id = c.customer_id
            WHERE (s.customer_id IS NULL OR s.state = 'idle')
              AND (s.cooldown_until IS NULL OR s.cooldown_until <= NOW())
              AND (s.last_prompted_at IS NULL OR s.last_prompted_at <= NOW() - make_interval(days => %s))
              {exclude_clause}
            ORDER BY c.customer_id ASC
            LIMIT %s
        """

        with self._conn.cursor() as cur:
            cur.execute(query, params)
            return [int(row[0]) for row in cur.fetchall()]

    def queue_customers(
        self,
        customer_ids: list[int],
        *,
        run_id: UUID,
        cooldown_days: int,
        pending_ttl_days: int,
        dry_run: bool = False,
    ) -> list[int]:
        """Atomically mark eligible customers as 'pending' and append 'queued' audit events."""
        if not customer_ids:
            return []
        if dry_run:
            return list(customer_ids)

        queued_ids: list[int] = []
        with self._conn.cursor() as cur:
            for customer_id in customer_ids:
                cur.execute(
                    """
                    INSERT INTO review_nudge_status (
                        customer_id,
                        state,
                        eligible_since,
                        eligible_until,
                        updated_at
                    )
                    VALUES (
                        %s,
                        'pending',
                        NOW(),
                        NOW() + make_interval(days => %s),
                        NOW()
                    )
                    ON CONFLICT (customer_id) DO UPDATE
                    SET state = 'pending',
                        eligible_since = NOW(),
                        eligible_until = NOW() + make_interval(days => %s),
                        updated_at = NOW()
                    WHERE review_nudge_status.state = 'idle'
                      AND (
                          review_nudge_status.cooldown_until IS NULL
                          OR review_nudge_status.cooldown_until <= NOW()
                      )
                      AND (
                          review_nudge_status.last_prompted_at IS NULL
                          OR review_nudge_status.last_prompted_at <= NOW() - make_interval(days => %s)
                      )
                    RETURNING customer_id
                    """,
                    (customer_id, pending_ttl_days, pending_ttl_days, cooldown_days),
                )
                row = cur.fetchone()
                if row is not None:
                    queued_ids.append(int(row[0]))

            if queued_ids:
                cur.executemany(
                    """
                    INSERT INTO review_nudge_events (customer_id, run_id, event_type)
                    VALUES (%s, %s, 'queued')
                    """,
                    [(cid, str(run_id)) for cid in queued_ids],
                )
        self._conn.commit()
        return queued_ids

    def mark_reviewed(self, customer_id: int, *, source: str = "manual_cli") -> None:
        """Permanently suppress review nudges for a customer who has already reviewed."""
        with self._conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO review_nudge_status (
                    customer_id,
                    state,
                    eligible_until,
                    reviewed_at,
                    reviewed_source,
                    updated_at
                )
                VALUES (%s, 'reviewed', NULL, NOW(), %s, NOW())
                ON CONFLICT (customer_id) DO UPDATE
                SET state = 'reviewed',
                    eligible_until = NULL,
                    reviewed_at = COALESCE(review_nudge_status.reviewed_at, NOW()),
                    reviewed_source = %s,
                    updated_at = NOW()
                """,
                (customer_id, source, source),
            )
            cur.execute(
                """
                INSERT INTO review_nudge_events (customer_id, event_type)
                VALUES (%s, 'manual_reviewed')
                """,
                (customer_id,),
            )
        self._conn.commit()

    def mark_opt_out(self, customer_id: int, *, reason: str = "manual_cli") -> None:
        """Permanently opt a customer out of review nudges."""
        with self._conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO review_nudge_status (
                    customer_id,
                    state,
                    eligible_until,
                    opted_out_at,
                    opt_out_reason,
                    updated_at
                )
                VALUES (%s, 'opted_out', NULL, NOW(), %s, NOW())
                ON CONFLICT (customer_id) DO UPDATE
                SET state = 'opted_out',
                    eligible_until = NULL,
                    opted_out_at = COALESCE(review_nudge_status.opted_out_at, NOW()),
                    opt_out_reason = %s,
                    updated_at = NOW()
                """,
                (customer_id, reason, reason),
            )
            cur.execute(
                """
                INSERT INTO review_nudge_events (customer_id, event_type)
                VALUES (%s, 'opted_out')
                """,
                (customer_id,),
            )
        self._conn.commit()

    def expire_all_pending(self, run_id: UUID) -> int:
        """Emergency helper to clear all currently queued pending nudges back to idle."""
        with self._conn.cursor() as cur:
            cur.execute(
                """
                UPDATE review_nudge_status
                SET state = 'idle',
                    eligible_until = NULL,
                    updated_at = NOW()
                WHERE state = 'pending'
                RETURNING customer_id
                """
            )
            expired_ids = [int(row[0]) for row in cur.fetchall()]
            if expired_ids:
                cur.executemany(
                    """
                    INSERT INTO review_nudge_events (customer_id, run_id, event_type)
                    VALUES (%s, %s, 'expired')
                    """,
                    [(cid, str(run_id)) for cid in expired_ids],
                )
        self._conn.commit()
        return len(expired_ids)

    def get_status_summary(self, *, days: int = 30) -> StatusSummary:
        """Return aggregate state counts and recent funnel event counts."""
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT state, COUNT(*)
                FROM review_nudge_status
                GROUP BY state
                """
            )
            counts_by_state = {str(state): int(cnt) for state, cnt in cur.fetchall()}

            cur.execute(
                """
                SELECT COUNT(*)
                FROM review_nudge_status
                WHERE state = 'pending'
                  AND (eligible_until IS NULL OR eligible_until > NOW())
                """
            )
            row = cur.fetchone()
            active_pending_count = int(row[0]) if row else 0

            cur.execute(
                """
                SELECT event_type, COUNT(*)
                FROM review_nudge_events
                WHERE created_at >= NOW() - make_interval(days => %s)
                GROUP BY event_type
                """,
                (days,),
            )
            events_in_window = {str(ev): int(cnt) for ev, cnt in cur.fetchall()}

        return StatusSummary(
            days=days,
            counts_by_state=counts_by_state,
            events_in_window=events_in_window,
            active_pending_count=active_pending_count,
        )
