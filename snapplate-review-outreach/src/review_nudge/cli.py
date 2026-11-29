"""Command-line interface for the SnapPlate review nudge bastion agent."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Sequence

from review_nudge.config import AgentConfig
from review_nudge.db import ReviewNudgeRepository, connect_postgres
from review_nudge.runner import LockUnavailableError, run_once


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="review-nudge",
        description="SnapPlate 24-hour in-app review nudge bastion agent.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional path to an agent .env file (overridden by process env vars).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser(
        "run",
        help="Scan food entries from the last 24 hours and queue eligible users.",
    )
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Query eligible users without modifying the database.",
    )
    run_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Cap how many eligible users are queued in this run.",
    )

    status_parser = subparsers.add_parser(
        "status",
        help="Print aggregate state counts and recent funnel event counts.",
    )
    status_parser.add_argument(
        "--days",
        type=int,
        default=30,
        help="Lookback window in days for event counts (default: 30).",
    )

    reviewed_parser = subparsers.add_parser(
        "mark-reviewed",
        help="Permanently mark a customer as having already reviewed SnapPlate.",
    )
    reviewed_parser.add_argument("--customer-id", type=int, required=True)
    reviewed_parser.add_argument(
        "--source",
        default="manual_cli",
        choices=("manual_cli", "in_app_cta", "already_reviewed_btn"),
    )

    opt_out_parser = subparsers.add_parser(
        "mark-opt-out",
        help="Permanently opt a customer out of in-app review nudges.",
    )
    opt_out_parser.add_argument("--customer-id", type=int, required=True)
    opt_out_parser.add_argument(
        "--reason",
        default="manual_cli",
        choices=("manual_cli", "dont_ask_again", "dismiss_cap"),
    )

    subparsers.add_parser(
        "expire-all",
        help="Emergency pause: expire all currently pending nudges back to idle.",
    )

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    conn_factory: Callable[[AgentConfig], object] = connect_postgres,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )

    try:
        config = AgentConfig.from_env(env_file=args.env_file)
    except (ValueError, FileNotFoundError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    conn = conn_factory(config)
    try:
        repo = ReviewNudgeRepository(conn)

        if args.command == "run":
            if args.limit is not None and args.limit < 1:
                print("--limit must be >= 1", file=sys.stderr)
                return 2
            try:
                summary = run_once(
                    config,
                    repo,
                    dry_run=args.dry_run,
                    limit=args.limit,
                )
            except LockUnavailableError as exc:
                print(str(exc), file=sys.stderr)
                return 3
            print(summary.to_json())
            return 0

        if args.command == "status":
            if args.days < 1:
                print("--days must be >= 1", file=sys.stderr)
                return 2
            summary = repo.get_status_summary(days=args.days)
            print(json.dumps(asdict(summary), indent=2, sort_keys=True))
            return 0

        if args.command == "mark-reviewed":
            repo.mark_reviewed(args.customer_id, source=args.source)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "action": "mark-reviewed",
                        "customer_id": args.customer_id,
                        "source": args.source,
                    }
                )
            )
            return 0

        if args.command == "mark-opt-out":
            repo.mark_opt_out(args.customer_id, reason=args.reason)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "action": "mark-opt-out",
                        "customer_id": args.customer_id,
                        "reason": args.reason,
                    }
                )
            )
            return 0

        if args.command == "expire-all":
            count = repo.expire_all_pending(uuid.uuid4())
            print(json.dumps({"ok": True, "action": "expire-all", "expired_count": count}))
            return 0

        parser.error(f"Unknown command: {args.command}")
        return 2
    finally:
        close = getattr(conn, "close", None)
        if callable(close):
            close()


if __name__ == "__main__":
    raise SystemExit(main())
