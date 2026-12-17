#!/usr/bin/env python3
"""CLI utility for full or filtered idempotent analytics rebuild."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import logging
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from redis.exceptions import RedisError  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine  # noqa: E402

from app.config import settings  # noqa: E402
from app.infrastructure.php_client import PHPClient, PHPClientError  # noqa: E402
from app.infrastructure.redis_client import RedisClient, RedisUnavailableError  # noqa: E402
from app.infrastructure.service_php_client import create_background_php_client  # noqa: E402
from app.orchestration.rebuild_service import (  # noqa: E402
    RebuildDataError,
    RebuildLockError,
    RebuildResult,
    RebuildService,
)

logger = logging.getLogger("scripts.rebuild_analytics")


def _parse_iso_date(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid date '{value}'. Expected ISO format YYYY-MM-DD.",
        ) from exc


def _parse_positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid integer value '{value}'.") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError(f"Value must be >= 1, got {parsed}.")
    return parsed


def _parse_positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid float value '{value}'.") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError(f"Value must be > 0, got {parsed}.")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rebuild_analytics.py",
        description="Run full or scoped idempotent recalculation of analytics tables.",
    )
    parser.add_argument(
        "--project-id",
        type=_parse_positive_int,
        default=None,
        help="Recalculate analytics only for the specified project ID.",
    )
    parser.add_argument(
        "--from",
        "--period-start",
        dest="period_start",
        type=_parse_iso_date,
        default=None,
        help="Start date (inclusive) in YYYY-MM-DD format.",
    )
    parser.add_argument(
        "--to",
        "--period-end",
        dest="period_end",
        type=_parse_iso_date,
        default=None,
        help="End date (inclusive) in YYYY-MM-DD format.",
    )
    parser.add_argument(
        "--batch-size",
        type=_parse_positive_int,
        default=500,
        help="Number of action_log events processed per batch (default: 500).",
    )
    parser.add_argument(
        "--lock-timeout",
        type=_parse_positive_float,
        default=60.0,
        help="Timeout in seconds while waiting for rebuild advisory lock (default: 60).",
    )
    parser.add_argument(
        "--token",
        type=str,
        default=None,
        help="Optional Bearer token for PHP backend API requests (defaults to PHP_API_TOKEN).",
    )
    parser.add_argument(
        "--skip-redis",
        action="store_true",
        help="Skip Redis cache invalidation after rebuild.",
    )
    parser.add_argument(
        "--skip-php",
        action="store_true",
        help="Do not query PHP backend API; derive everything from analytics_action_log.",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if (
        args.period_start is not None
        and args.period_end is not None
        and args.period_start > args.period_end
    ):
        parser.error("--from date cannot be greater than --to date.")
    return args


def _resolve_verify_ssl() -> bool:
    raw = os.getenv("PHP_API_VERIFY_SSL")
    if raw is None:
        return settings.php_api_verify_ssl
    return raw.strip().lower() in {"1", "true", "yes", "on"}


async def run_rebuild(
    *,
    project_id: int | None = None,
    period_start: dt.date | None = None,
    period_end: dt.date | None = None,
    batch_size: int = 500,
    lock_timeout: float = 60.0,
    token: str | None = None,
    skip_redis: bool = False,
    skip_php: bool = False,
    db_engine: AsyncEngine | None = None,
    redis_client: RedisClient | None = None,
    php_client: PHPClient | None = None,
) -> RebuildResult:
    """Execute analytics rebuild with progress output and managed resources."""
    owns_engine = db_engine is None
    owns_redis = redis_client is None and not skip_redis
    owns_php = php_client is None and not skip_php

    resolved_token = token if token is not None else (os.getenv("PHP_API_TOKEN") or None)
    scope_label = f"project_id={project_id}" if project_id is not None else "all projects"
    period_label = (
        f"{period_start.isoformat() if period_start else '*'}.."
        f"{period_end.isoformat() if period_end else '*'}"
    )

    print(
        f"[1/4] Starting analytics rebuild ({scope_label}, period={period_label}, "
        f"batch_size={batch_size})...",
        flush=True,
    )

    engine = db_engine or create_async_engine(
        os.getenv("MYSQL_DSN", settings.mysql_dsn),
        pool_pre_ping=True,
    )
    active_redis: RedisClient | None = redis_client
    active_php: PHPClient | None = php_client

    start_mono = time.monotonic()
    try:
        print("[2/4] Verifying MySQL connection and initializing clients...", flush=True)
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

        if owns_redis:
            candidate_redis = RedisClient(redis_url=os.getenv("REDIS_URL", settings.redis_url))
            try:
                await candidate_redis.connect()
                active_redis = candidate_redis
            except (RedisUnavailableError, RedisError, OSError) as exc:
                logger.warning("Redis unavailable, continuing without cache invalidation: %s", exc)
                print(
                    f"[warn] Redis unavailable ({exc}); cache invalidation will be skipped.",
                    flush=True,
                )
                active_redis = None

        if owns_php:
            active_php = create_background_php_client(
                base_url=os.getenv("PHP_API_URL", settings.php_api_url),
                verify_ssl=_resolve_verify_ssl(),
            )
            await active_php.connect()

        print("[3/4] Replaying action_log events and recalculating metrics...", flush=True)
        service = RebuildService(
            engine,
            redis_client=active_redis,
            php_client=active_php,
            batch_size=batch_size,
            lock_timeout_seconds=lock_timeout,
        )
        result = await service.rebuild(
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
            batch_size=batch_size,
            token=resolved_token,
        )

        elapsed = time.monotonic() - start_mono
        print(
            f"[4/4] Rebuild finished ({result.status}) in {elapsed:.2f}s: "
            f"processed_events={result.processed_events}, "
            f"batches={result.batches_processed}, "
            f"skipped={result.skipped_events}, "
            f"dwell_time={result.dwell_time_records}, "
            f"task_load={result.task_load_records}, "
            f"ktu={result.ktu_records}, "
            f"summary={result.summary_records}, "
            f"cache_invalidated={result.cache_keys_invalidated}",
            flush=True,
        )
        return result
    finally:
        if owns_php and active_php is not None:
            await active_php.close()
        if owns_redis and active_redis is not None:
            await active_redis.close()
        if owns_engine:
            await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", settings.log_level).upper(),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    args = parse_args(argv)
    try:
        asyncio.run(
            run_rebuild(
                project_id=args.project_id,
                period_start=args.period_start,
                period_end=args.period_end,
                batch_size=args.batch_size,
                lock_timeout=args.lock_timeout,
                token=args.token,
                skip_redis=args.skip_redis,
                skip_php=args.skip_php,
            ),
        )
    except (
        RebuildDataError,
        RebuildLockError,
        PHPClientError,
        SQLAlchemyError,
        OSError,
        ValueError,
        RuntimeError,
    ) as exc:
        print(f"ERROR: Analytics rebuild failed: {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
