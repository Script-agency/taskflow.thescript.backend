#!/usr/bin/env python3
"""CLI utility for calculating KTU for a single project or all projects."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import logging
import os
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import select, text  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.calculators.ktu import KtuCalculator, resolve_ktu_period  # noqa: E402
from app.config import settings  # noqa: E402
from app.infrastructure.db import (  # noqa: E402
    ActionLogModel,
    AnalyticsSummaryModel,
    KtuRecordModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
)
from app.infrastructure.php_client import PHPClient, PHPClientError  # noqa: E402
from app.infrastructure.repositories import KtuRepository  # noqa: E402
from app.infrastructure.service_php_client import create_background_php_client  # noqa: E402

logger = logging.getLogger("scripts.calculate_ktu")


@dataclass(frozen=True)
class ProjectKtuRunStats:
    project_id: int
    records_count: int
    total_sp: Decimal
    succeeded: bool
    error: str | None = None


@dataclass(frozen=True)
class KtuBatchSummary:
    period_start: dt.date
    period_end: dt.date
    projects_total: int
    projects_succeeded: int
    projects_failed: int
    records_written: int
    results: tuple[ProjectKtuRunStats, ...]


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="calculate_ktu.py",
        description="Calculate and persist KTU (labor participation coefficient) for projects.",
    )
    target_group = parser.add_mutually_exclusive_group(required=True)
    target_group.add_argument(
        "--project-id",
        type=_parse_positive_int,
        default=None,
        help="Calculate KTU for a specific project ID (e.g. --project-id=42).",
    )
    target_group.add_argument(
        "--all",
        action="store_true",
        dest="all_projects",
        help="Calculate KTU for all available projects.",
    )
    parser.add_argument(
        "--from",
        "--period-start",
        dest="period_start",
        type=_parse_iso_date,
        default=None,
        help="Period start date in YYYY-MM-DD format (defaults to first day of current month).",
    )
    parser.add_argument(
        "--to",
        "--period-end",
        dest="period_end",
        type=_parse_iso_date,
        default=None,
        help="Period end date in YYYY-MM-DD format (defaults to last day of current month).",
    )
    parser.add_argument(
        "--token",
        type=str,
        default=None,
        help="Optional Bearer token for PHP backend API requests (defaults to PHP_API_TOKEN).",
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


async def _discover_db_project_ids(session: AsyncSession) -> set[int]:
    project_ids: set[int] = set()
    queries = (
        select(ActionLogModel.project_id).where(ActionLogModel.project_id.is_not(None)).distinct(),
        select(KtuRecordModel.project_id).distinct(),
        select(TaskDwellTimeModel.project_id)
        .where(TaskDwellTimeModel.project_id.is_not(None))
        .distinct(),
        select(UserTaskLoadModel.project_id)
        .where(UserTaskLoadModel.project_id.is_not(None))
        .distinct(),
        select(AnalyticsSummaryModel.scope_id)
        .where(AnalyticsSummaryModel.scope_type == "project")
        .distinct(),
    )
    for stmt in queries:
        for raw_id in (await session.scalars(stmt)).all():
            if raw_id is not None and int(raw_id) >= 1:
                project_ids.add(int(raw_id))
    return project_ids


async def _discover_all_project_ids(
    session: AsyncSession,
    php_client: PHPClient,
    *,
    token: str | None,
) -> list[int]:
    project_ids: set[int] = set()

    try:
        php_projects = await php_client.get_projects(token=token)
    except PHPClientError as exc:
        logger.warning("Failed to list projects from PHP API, falling back to MySQL: %s", exc)
        db_project_ids = await _discover_db_project_ids(session)
        if not db_project_ids:
            raise RuntimeError(
                f"Unable to discover projects from PHP API ({exc}) and MySQL has no projects",
            ) from exc
        return sorted(db_project_ids)

    for item in php_projects:
        raw_id = item.get("id")
        if raw_id is None or isinstance(raw_id, bool):
            continue
        try:
            pid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if pid >= 1:
            project_ids.add(pid)

    return sorted(project_ids)


async def run_calculate_ktu(
    *,
    project_id: int | None = None,
    all_projects: bool = False,
    period_start: dt.date | None = None,
    period_end: dt.date | None = None,
    token: str | None = None,
    db_engine: AsyncEngine | None = None,
    php_client: PHPClient | None = None,
) -> KtuBatchSummary:
    """Calculate KTU for a single project or all projects and persist results in MySQL."""
    if not all_projects and project_id is None:
        raise ValueError("Either project_id or all_projects=True must be provided")
    if all_projects and project_id is not None:
        raise ValueError("Cannot specify both project_id and all_projects=True")
    if project_id is not None and project_id < 1:
        raise ValueError("project_id must be >= 1")

    start_date, end_date = resolve_ktu_period(period_start, period_end)
    resolved_token = token if token is not None else (os.getenv("PHP_API_TOKEN") or None)

    owns_engine = db_engine is None
    owns_php = php_client is None

    engine = db_engine or create_async_engine(
        os.getenv("MYSQL_DSN", settings.mysql_dsn),
        pool_pre_ping=True,
    )
    active_php = php_client or create_background_php_client(
        base_url=os.getenv("PHP_API_URL", settings.php_api_url),
        verify_ssl=_resolve_verify_ssl(),
    )

    session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    start_mono = time.monotonic()
    try:
        print(
            f"[1/3] Connecting to MySQL and PHP API (period={start_date.isoformat()}.."
            f"{end_date.isoformat()})...",
            flush=True,
        )
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

        if owns_php:
            await active_php.connect()

        async with session_factory() as session:
            if all_projects:
                target_ids = await _discover_all_project_ids(
                    session,
                    active_php,
                    token=resolved_token,
                )
            else:
                assert project_id is not None
                target_ids = [project_id]

            total_projects = len(target_ids)
            if total_projects == 0:
                print("[2/3] No projects found for KTU calculation.", flush=True)
                print("[3/3] KTU calculation finished: 0 projects processed.", flush=True)
                return KtuBatchSummary(
                    period_start=start_date,
                    period_end=end_date,
                    projects_total=0,
                    projects_succeeded=0,
                    projects_failed=0,
                    records_written=0,
                    results=(),
                )

            print(
                f"[2/3] Calculating KTU for {total_projects} project(s)...",
                flush=True,
            )
            calculator = KtuCalculator(
                repository=KtuRepository(session),
                php_client=active_php,
            )

            stats: list[ProjectKtuRunStats] = []
            for idx, pid in enumerate(target_ids, start=1):
                print(
                    f"  [{idx}/{total_projects}] Project #{pid}: "
                    "fetching tasks and calculating KTU...",
                    flush=True,
                )
                try:
                    records = await calculator.calculate_for_project(
                        pid,
                        period_start=start_date,
                        period_end=end_date,
                        token=resolved_token,
                        persist=True,
                        auto_commit=True,
                    )
                except (PHPClientError, SQLAlchemyError, ValueError) as exc:
                    await session.rollback()
                    err_msg = str(exc)
                    print(
                        f"  [{idx}/{total_projects}] Project #{pid}: FAILED ({err_msg})",
                        file=sys.stderr,
                        flush=True,
                    )
                    stats.append(
                        ProjectKtuRunStats(
                            project_id=pid,
                            records_count=0,
                            total_sp=Decimal("0.00"),
                            succeeded=False,
                            error=err_msg,
                        ),
                    )
                    continue

                total_sp = records[0].total_sp_sum if records else Decimal("0.00")
                print(
                    f"  [{idx}/{total_projects}] Project #{pid}: OK "
                    f"(users={len(records)}, total_sp={total_sp})",
                    flush=True,
                )
                stats.append(
                    ProjectKtuRunStats(
                        project_id=pid,
                        records_count=len(records),
                        total_sp=total_sp,
                        succeeded=True,
                    ),
                )

            succeeded_count = sum(1 for item in stats if item.succeeded)
            failed_count = total_projects - succeeded_count
            records_written = sum(item.records_count for item in stats)
            elapsed = time.monotonic() - start_mono

            print(
                f"[3/3] KTU calculation finished in {elapsed:.2f}s: "
                f"projects={total_projects}, succeeded={succeeded_count}, "
                f"failed={failed_count}, records_written={records_written}",
                flush=True,
            )
            return KtuBatchSummary(
                period_start=start_date,
                period_end=end_date,
                projects_total=total_projects,
                projects_succeeded=succeeded_count,
                projects_failed=failed_count,
                records_written=records_written,
                results=tuple(stats),
            )
    finally:
        if owns_php:
            await active_php.close()
        if owns_engine:
            await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", settings.log_level).upper(),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    args = parse_args(argv)
    try:
        summary = asyncio.run(
            run_calculate_ktu(
                project_id=args.project_id,
                all_projects=args.all_projects,
                period_start=args.period_start,
                period_end=args.period_end,
                token=args.token,
            ),
        )
    except (SQLAlchemyError, OSError, ValueError, RuntimeError) as exc:
        print(f"ERROR: KTU calculation failed: {exc}", file=sys.stderr, flush=True)
        return 1

    return 1 if summary.projects_failed > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
