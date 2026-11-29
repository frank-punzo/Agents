"""Unit tests for the review-nudge CLI subcommands and exit codes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from review_nudge.cli import main
from tests.test_db_and_runner import FakeConnection


def _env_file(tmp_path: Path) -> Path:
    path = tmp_path / "agent.env"
    path.write_text(
        "\n".join(
            [
                "PGHOST=localhost",
                "PGPASSWORD=test",
                f"LOCK_FILE_PATH={tmp_path / 'cli.lock'}",
            ]
        ),
        encoding="utf-8",
    )
    return path


def test_cli_run_dry_run_outputs_json_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = FakeConnection(queued_results=[[(1,)], [(10,), (20,)]])
    code = main(
        ["--env-file", str(_env_file(tmp_path)), "run", "--dry-run", "--limit", "10"],
        conn_factory=lambda _cfg: conn,
    )
    assert code == 0
    assert conn.closed is True
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["expired_count"] == 1
    assert payload["queued_count"] == 2
    assert payload["eligible_customer_ids"] == [10, 20]


def test_cli_status_prints_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = FakeConnection(
        queued_results=[
            [("idle", 12), ("pending", 4), ("reviewed", 9)],
            [(4,)],
            [("queued", 15), ("shown", 11), ("cta_clicked", 5)],
        ]
    )
    code = main(
        ["--env-file", str(_env_file(tmp_path)), "status", "--days", "30"],
        conn_factory=lambda _cfg: conn,
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["days"] == 30
    assert payload["active_pending_count"] == 4
    assert payload["counts_by_state"] == {"idle": 12, "pending": 4, "reviewed": 9}
    assert payload["events_in_window"] == {"cta_clicked": 5, "queued": 15, "shown": 11}


def test_cli_mark_reviewed_and_opt_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env_path = _env_file(tmp_path)

    conn1 = FakeConnection()
    assert (
        main(
            ["--env-file", str(env_path), "mark-reviewed", "--customer-id", "42"],
            conn_factory=lambda _cfg: conn1,
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["customer_id"] == 42

    conn2 = FakeConnection()
    assert (
        main(
            ["--env-file", str(env_path), "mark-opt-out", "--customer-id", "43"],
            conn_factory=lambda _cfg: conn2,
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["customer_id"] == 43


def test_cli_returns_exit_2_on_missing_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PGHOST", raising=False)
    monkeypatch.delenv("PGPASSWORD", raising=False)
    monkeypatch.delenv("DB_PASSWORD_SECRET_ID", raising=False)
    assert main(["run", "--dry-run"]) == 2
