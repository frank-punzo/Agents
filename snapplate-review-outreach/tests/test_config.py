"""Unit tests for AgentConfig loading, validation, and Secrets Manager parsing."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

from review_nudge.config import AgentConfig, fetch_secret_password, validate_sql_identifier


def test_validate_sql_identifier_accepts_safe_names() -> None:
    assert validate_sql_identifier("created_at", "col") == "created_at"
    assert validate_sql_identifier("food_entries", "table") == "food_entries"


@pytest.mark.parametrize("bad", ["created_at; DROP TABLE customers;", "123col", "foo-bar", ""])
def test_validate_sql_identifier_rejects_unsafe_names(bad: str) -> None:
    with pytest.raises(ValueError):
        validate_sql_identifier(bad, "col")


def test_from_env_parses_defaults_and_exclusions() -> None:
    cfg = AgentConfig.from_env(
        environ={
            "PGHOST": "db.internal",
            "PGPASSWORD": "secret",
            "EXCLUDE_CUSTOMER_IDS": " 42, 7, 42, ",
        }
    )
    assert cfg.pg_host == "db.internal"
    assert cfg.pg_port == 5432
    assert cfg.pg_database == "snapplate"
    assert cfg.pg_user == "review_nudge_agent"
    assert cfg.lookback_hours == 24
    assert cfg.cooldown_days == 30
    assert cfg.pending_ttl_days == 7
    assert cfg.min_entries_in_window == 1
    assert cfg.min_lifetime_entries == 1
    assert cfg.max_queued_per_run == 500
    assert cfg.exclude_customer_ids == (7, 42)


def test_from_env_reads_env_file_and_allows_process_override(tmp_path: Path) -> None:
    env_file = tmp_path / "agent.env"
    env_file.write_text(
        "\n".join(
            [
                "# Comment line",
                "PGHOST=file-host",
                "DB_PASSWORD_SECRET_ID='snapplate/prod/review-nudge-agent'",
                "LOOKBACK_HOURS=25",
                "FOOD_ENTRIES_TIMESTAMP_COL=logged_at",
            ]
        ),
        encoding="utf-8",
    )
    cfg = AgentConfig.from_env(
        environ={"LOOKBACK_HOURS": "48"},
        env_file=env_file,
    )
    assert cfg.pg_host == "file-host"
    assert cfg.db_password_secret_id == "snapplate/prod/review-nudge-agent"
    assert cfg.lookback_hours == 48
    assert cfg.food_entries_timestamp_col == "logged_at"


def test_from_env_requires_host_and_password_or_secret() -> None:
    with pytest.raises(ValueError, match="PGHOST"):
        AgentConfig.from_env(environ={"PGPASSWORD": "pw"})

    with pytest.raises(ValueError, match="PGPASSWORD or DB_PASSWORD_SECRET_ID"):
        AgentConfig.from_env(environ={"PGHOST": "db.internal"})


def test_fetch_secret_password_handles_json_and_plaintext(monkeypatch: pytest.MonkeyPatch) -> None:
    responses = [
        {"SecretString": json.dumps({"password": "json-pw"})},
        {"SecretString": "plain-pw\n"},
    ]

    class FakeClient:
        def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
            assert SecretId == "my-secret"
            return responses.pop(0)

    fake_boto3 = types.SimpleNamespace(client=lambda service, region_name: FakeClient())
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

    assert fetch_secret_password("my-secret", "us-east-1") == "json-pw"
    assert fetch_secret_password("my-secret", "us-east-1") == "plain-pw"
