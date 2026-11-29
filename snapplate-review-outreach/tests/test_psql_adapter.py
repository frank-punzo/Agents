"""Unit tests for the zero-dependency psql adapter and AWS CLI secret fallback."""

from __future__ import annotations

import builtins
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from review_nudge.config import AgentConfig, fetch_secret_password
from review_nudge.db import ReviewNudgeRepository, connect_postgres
from review_nudge.psql_adapter import (
    PsqlConnection,
    PsqlError,
    format_sql_literal,
    render_sql,
)


def _make_config(tmp_path: Path, **overrides: str) -> AgentConfig:
    env = {
        "PGHOST": "db.internal",
        "PGPASSWORD": "top-secret-password",
        "DB_DRIVER": "psql",
        "PSQL_BIN": "/usr/bin/psql",
        "LOCK_FILE_PATH": str(tmp_path / "agent.lock"),
        **overrides,
    }
    return AgentConfig.from_env(environ=env)


def test_format_sql_literal_escapes_strings_and_formats_int_arrays() -> None:
    assert format_sql_literal(None) == "NULL"
    assert format_sql_literal(True) == "TRUE"
    assert format_sql_literal(42) == "42"
    assert format_sql_literal([10, 20]) == "ARRAY[10,20]::integer[]"
    assert format_sql_literal([]) == "ARRAY[]::integer[]"
    assert format_sql_literal("O'Reilly; DROP TABLE customers;--") == "'O''Reilly; DROP TABLE customers;--'"


def test_format_sql_literal_rejects_nul_bytes_and_unknown_types() -> None:
    with pytest.raises(ValueError, match="NUL"):
        format_sql_literal("bad\x00str")
    with pytest.raises(TypeError):
        format_sql_literal({"a": 1})


def test_render_sql_validates_placeholder_count() -> None:
    assert render_sql("SELECT %s, %s", (1, "ok")) == "SELECT 1, 'ok'"
    with pytest.raises(ValueError, match="placeholder count"):
        render_sql("SELECT %s, %s", (1,))


def test_psql_connection_passes_password_in_env_and_parses_rows(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"cmd": cmd, **kwargs})
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout="idle\x1f12\npending\x1f3\n",
            stderr="",
        )

    cfg = _make_config(tmp_path)
    conn = PsqlConnection(cfg, runner=fake_runner)

    with conn.cursor() as cur:
        cur.execute("SELECT state, COUNT(*) FROM review_nudge_status GROUP BY state")
        rows = cur.fetchall()

    assert rows == [("idle", "12"), ("pending", "3")]
    assert len(calls) == 1
    assert calls[0]["cmd"][0] == "/usr/bin/psql"
    # Password is in env, NEVER in command-line args
    assert "top-secret-password" not in " ".join(calls[0]["cmd"])
    assert calls[0]["env"]["PGPASSWORD"] == "top-secret-password"
    assert calls[0]["env"]["PGSSLMODE"] == "require"


def test_psql_connection_executemany_wraps_in_single_transaction(tmp_path: Path) -> None:
    captured_input: list[str] = []

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_input.append(kwargs["input"])
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    cfg = _make_config(tmp_path)
    conn = PsqlConnection(cfg, runner=fake_runner)

    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO review_nudge_events (customer_id, event_type) VALUES (%s, %s)",
            [(1, "queued"), (2, "queued")],
        )

    assert len(captured_input) == 1
    script = captured_input[0]
    assert script.startswith("BEGIN;\n")
    assert script.endswith("\nCOMMIT;\n")
    assert "VALUES (1, 'queued');" in script
    assert "VALUES (2, 'queued');" in script


def test_psql_connection_raises_on_nonzero_exit(tmp_path: Path) -> None:
    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=cmd, returncode=2, stdout="", stderr="FATAL: password authentication failed"
        )

    cfg = _make_config(tmp_path)
    conn = PsqlConnection(cfg, runner=fake_runner)
    with pytest.raises(PsqlError, match="password authentication failed"):
        with conn.cursor() as cur:
            cur.execute("SELECT 1")


def test_connect_postgres_selects_psql_when_driver_is_psql(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, DB_DRIVER="psql")
    conn = connect_postgres(cfg)
    assert isinstance(conn, PsqlConnection)


def test_repository_works_end_to_end_over_psql_connection(tmp_path: Path) -> None:
    responses = [
        "10\n22\n",  # find_eligible_customers
    ]

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout=responses.pop(0), stderr=""
        )

    cfg = _make_config(tmp_path, EXCLUDE_CUSTOMER_IDS="99")
    conn = PsqlConnection(cfg, runner=fake_runner)
    repo = ReviewNudgeRepository(conn)

    assert repo.find_eligible_customers(cfg) == [10, 22]


def test_fetch_secret_password_falls_back_to_aws_cli_when_boto3_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "boto3":
            raise ImportError("No module named 'boto3'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps({"password": "cli-secret-pw"}) + "\n",
            stderr="",
        ),
    )

    assert fetch_secret_password("snapplate/prod/review-nudge-agent", "us-east-1") == "cli-secret-pw"
