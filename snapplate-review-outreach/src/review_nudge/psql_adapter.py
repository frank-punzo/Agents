"""Zero-dependency PostgreSQL adapter backed by the system `psql` binary.

Designed for air-gapped Linux bastion hosts (Python 3.9+, `/usr/bin/psql`)
where `pip install psycopg` is unavailable. Credentials are passed strictly via
subprocess environment variables (`PGPASSWORD`), never in command-line args.
"""

from __future__ import annotations

import os
import re
import subprocess
from typing import Any, Callable, Iterable, Sequence

from review_nudge.config import AgentConfig

_FIELD_SEP = "\x1f"
_PLACEHOLDER_RE = re.compile(r"%s")


def format_sql_literal(value: Any) -> str:
    """Safely format a Python scalar or list of ints into a PostgreSQL SQL literal."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (list, tuple)):
        if not value:
            return "ARRAY[]::integer[]"
        elements = [format_sql_literal(item) for item in value]
        if all(isinstance(item, int) and not isinstance(item, bool) for item in value):
            return f"ARRAY[{','.join(elements)}]::integer[]"
        return f"ARRAY[{','.join(elements)}]"
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("NUL byte not allowed in SQL string parameter.")
        escaped = value.replace("'", "''")
        return f"'{escaped}'"
    raise TypeError(f"Unsupported SQL parameter type: {type(value).__name__}")


def render_sql(sql: str, params: Sequence[Any] | None = None) -> str:
    """Substitute `%s` placeholders with safely escaped PostgreSQL literals."""
    if params is None:
        return sql
    values = list(params)
    placeholders = _PLACEHOLDER_RE.findall(sql)
    if len(placeholders) != len(values):
        raise ValueError(
            f"SQL placeholder count ({len(placeholders)}) does not match "
            f"parameter count ({len(values)})."
        )
    idx = 0

    def _replace(_match: re.Match[str]) -> str:
        nonlocal idx
        lit = format_sql_literal(values[idx])
        idx += 1
        return lit

    return _PLACEHOLDER_RE.sub(_replace, sql)


class PsqlError(RuntimeError):
    """Raised when the underlying `psql` subprocess exits with an error."""


class PsqlCursor:
    """DB-API-like cursor delegating SQL execution to `psql`."""

    def __init__(self, conn: "PsqlConnection") -> None:
        self._conn = conn
        self._rows: list[tuple[str, ...]] = []

    def __enter__(self) -> "PsqlCursor":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> None:
        rendered = render_sql(sql, params)
        self._rows = self._conn._run_psql(f"{rendered.rstrip().rstrip(';')};\n")

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> None:
        statements = [f"{render_sql(sql, p).rstrip().rstrip(';')};" for p in seq_of_params]
        if not statements:
            self._rows = []
            return
        script = "BEGIN;\n" + "\n".join(statements) + "\nCOMMIT;\n"
        self._rows = self._conn._run_psql(script)

    def fetchall(self) -> list[tuple[str, ...]]:
        return list(self._rows)

    def fetchone(self) -> tuple[str, ...] | None:
        return self._rows[0] if self._rows else None


class PsqlConnection:
    """DB-API-like connection using `/usr/bin/psql` over TLS."""

    def __init__(
        self,
        config: AgentConfig,
        *,
        password: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self._config = config
        self._password = password if password is not None else config.resolve_db_password()
        self._runner = runner

    def cursor(self) -> PsqlCursor:
        return PsqlCursor(self)

    def commit(self) -> None:
        # Each statement/batch runs in its own transaction inside psql.
        return None

    def close(self) -> None:
        return None

    def _run_psql(self, sql_script: str) -> list[tuple[str, ...]]:
        env = dict(os.environ)
        env.update(
            {
                "PGHOST": self._config.pg_host,
                "PGPORT": str(self._config.pg_port),
                "PGDATABASE": self._config.pg_database,
                "PGUSER": self._config.pg_user,
                "PGPASSWORD": self._password,
                "PGSSLMODE": self._config.pg_sslmode,
                "PGCONNECT_TIMEOUT": "10",
            }
        )
        cmd = [
            self._config.psql_bin,
            "-X",
            "-q",
            "-t",
            "-A",
            "-v",
            "ON_ERROR_STOP=1",
            "-F",
            _FIELD_SEP,
        ]
        result = self._runner(
            cmd,
            input=sql_script,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            raise PsqlError(f"psql failed (exit {result.returncode}): {stderr}")

        rows: list[tuple[str, ...]] = []
        for line in result.stdout.splitlines():
            if line == "":
                continue
            rows.append(tuple(line.split(_FIELD_SEP)))
        return rows
