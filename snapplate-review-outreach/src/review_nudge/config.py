"""Configuration loader with optional .env file and AWS Secrets Manager support."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

_SQL_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def validate_sql_identifier(value: str, label: str) -> str:
    """Validate a table or column identifier before interpolating into SQL."""
    cleaned = value.strip()
    if not _SQL_IDENTIFIER_RE.match(cleaned):
        raise ValueError(
            f"Invalid SQL identifier for {label}: {value!r}. "
            "Must match ^[a-z_][a-z0-9_]*$."
        )
    return cleaned


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE .env file without external dependencies."""
    values: dict[str, str] = {}
    if not path.exists():
        raise FileNotFoundError(f"Environment file not found: {path}")

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def _parse_int(env: Mapping[str, str], key: str, default: int, *, minimum: int = 1) -> int:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        parsed = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{key} must be an integer, got {raw!r}") from exc
    if parsed < minimum:
        raise ValueError(f"{key} must be >= {minimum}, got {parsed}")
    return parsed


def _parse_customer_ids(raw: str | None) -> tuple[int, ...]:
    if not raw or not raw.strip():
        return ()
    result: list[int] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            result.append(int(token))
        except ValueError as exc:
            raise ValueError(f"EXCLUDE_CUSTOMER_IDS contains non-integer value: {token!r}") from exc
    return tuple(sorted(set(result)))


def _extract_password_from_secret_string(secret_str: str, secret_id: str) -> str:
    try:
        parsed = json.loads(secret_str)
    except json.JSONDecodeError:
        return secret_str.strip()

    if isinstance(parsed, dict):
        for key in ("password", "db_password", "PGPASSWORD"):
            if parsed.get(key):
                return str(parsed[key])
        raise ValueError(
            f"JSON secret {secret_id!r} missing 'password' or 'db_password' key."
        )
    return str(parsed)


def fetch_secret_password(secret_id: str, region: str) -> str:
    """Fetch a database password from AWS Secrets Manager.

    Uses `boto3` when installed and automatically falls back to the `aws` CLI
    on minimal Linux bastions without third-party Python packages.
    """
    try:
        import boto3  # type: ignore[import-not-found]
    except ImportError:
        result = subprocess.run(
            [
                "aws",
                "secretsmanager",
                "get-secret-value",
                "--region",
                region,
                "--secret-id",
                secret_id,
                "--query",
                "SecretString",
                "--output",
                "text",
                "--cli-connect-timeout",
                "10",
                "--cli-read-timeout",
                "10",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Failed to fetch secret {secret_id!r} via aws CLI: {result.stderr.strip()}"
            )
        secret_str = result.stdout.strip()
        if not secret_str or secret_str == "None":
            raise ValueError(f"Secret {secret_id!r} does not contain a SecretString.")
        return _extract_password_from_secret_string(secret_str, secret_id)

    client = boto3.client("secretsmanager", region_name=region)
    response = client.get_secret_value(SecretId=secret_id)
    secret_str = response.get("SecretString")
    if not secret_str:
        raise ValueError(f"Secret {secret_id!r} does not contain a SecretString.")
    return _extract_password_from_secret_string(secret_str, secret_id)


@dataclass(frozen=True)
class AgentConfig:
    """Typed runtime configuration for the SnapPlate review nudge agent."""

    pg_host: str
    pg_port: int
    pg_database: str
    pg_user: str
    pg_password: str | None
    pg_sslmode: str
    db_driver: str
    psql_bin: str
    db_password_secret_id: str | None
    aws_region: str
    food_entries_table: str
    food_entries_customer_id_col: str
    food_entries_timestamp_col: str
    lookback_hours: int
    cooldown_days: int
    pending_ttl_days: int
    min_entries_in_window: int
    min_lifetime_entries: int
    max_queued_per_run: int
    exclude_customer_ids: tuple[int, ...]
    lock_file_path: str

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        env_file: Path | None = None,
    ) -> "AgentConfig":
        merged: dict[str, str] = {}
        if env_file is not None:
            merged.update(parse_env_file(env_file))
        merged.update(os.environ if environ is None else environ)

        pg_host = merged.get("PGHOST", "").strip()
        if not pg_host:
            raise ValueError("PGHOST is required.")

        pg_database = merged.get("PGDATABASE", "snapplate").strip() or "snapplate"
        pg_user = merged.get("PGUSER", "review_nudge_agent").strip() or "review_nudge_agent"
        pg_password = merged.get("PGPASSWORD") or None
        db_password_secret_id = merged.get("DB_PASSWORD_SECRET_ID") or None
        if not pg_password and not db_password_secret_id:
            raise ValueError("Either PGPASSWORD or DB_PASSWORD_SECRET_ID must be set.")

        db_driver = merged.get("DB_DRIVER", "auto").strip().lower() or "auto"
        if db_driver not in ("auto", "psql", "psycopg"):
            raise ValueError(f"DB_DRIVER must be auto, psql, or psycopg; got {db_driver!r}")

        return cls(
            pg_host=pg_host,
            pg_port=_parse_int(merged, "PGPORT", 5432, minimum=1),
            pg_database=pg_database,
            pg_user=pg_user,
            pg_password=pg_password,
            pg_sslmode=merged.get("PGSSLMODE", "require").strip() or "require",
            db_driver=db_driver,
            psql_bin=merged.get("PSQL_BIN", "psql").strip() or "psql",
            db_password_secret_id=db_password_secret_id,
            aws_region=merged.get("AWS_REGION", "us-east-1").strip() or "us-east-1",
            food_entries_table=validate_sql_identifier(
                merged.get("FOOD_ENTRIES_TABLE", "food_entries"),
                "FOOD_ENTRIES_TABLE",
            ),
            food_entries_customer_id_col=validate_sql_identifier(
                merged.get("FOOD_ENTRIES_CUSTOMER_ID_COL", "food_entry_customer_id"),
                "FOOD_ENTRIES_CUSTOMER_ID_COL",
            ),
            food_entries_timestamp_col=validate_sql_identifier(
                merged.get("FOOD_ENTRIES_TIMESTAMP_COL", "created_at"),
                "FOOD_ENTRIES_TIMESTAMP_COL",
            ),
            lookback_hours=_parse_int(merged, "LOOKBACK_HOURS", 24, minimum=1),
            cooldown_days=_parse_int(merged, "COOLDOWN_DAYS", 30, minimum=1),
            pending_ttl_days=_parse_int(merged, "PENDING_TTL_DAYS", 7, minimum=1),
            min_entries_in_window=_parse_int(merged, "MIN_ENTRIES_IN_WINDOW", 1, minimum=1),
            min_lifetime_entries=_parse_int(merged, "MIN_LIFETIME_ENTRIES", 1, minimum=1),
            max_queued_per_run=_parse_int(merged, "MAX_QUEUED_PER_RUN", 500, minimum=1),
            exclude_customer_ids=_parse_customer_ids(merged.get("EXCLUDE_CUSTOMER_IDS")),
            lock_file_path=merged.get("LOCK_FILE_PATH", "/tmp/snapplate-review-nudge.lock").strip(),
        )

    def resolve_db_password(self) -> str:
        """Return DB password from env or fetch it from AWS Secrets Manager."""
        if self.pg_password:
            return self.pg_password
        assert self.db_password_secret_id is not None
        return fetch_secret_password(self.db_password_secret_id, self.aws_region)
