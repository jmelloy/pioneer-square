#!/usr/bin/env python3
"""Fill NULL message/log ULIDs in committed batches; requires the ULID schema PR.

Writes to DATABASE_URL. Integer IDs and references are never changed.
Run again after interruption; already populated ULIDs are skipped.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

TABLES = ("messages", "task_logs")
MAX_BATCH_SIZE = 10_000


def batch_size_arg(value: str) -> int:
    size = int(value)
    if not 1 <= size <= MAX_BATCH_SIZE:
        raise argparse.ArgumentTypeError(f"batch size must be between 1 and {MAX_BATCH_SIZE}")
    return size


async def backfill_table(engine: AsyncEngine, table: str, batch_size: int) -> int:
    """Return remaining NULLs, including rows outside this run's fixed ID bounds."""
    if table not in TABLES:
        raise ValueError(f"unsupported table: {table}")
    if not 1 <= batch_size <= MAX_BATCH_SIZE:
        raise ValueError(f"batch size must be between 1 and {MAX_BATCH_SIZE}")
    timestamp_column = "created_at" if table == "messages" else "timestamp"

    async with engine.begin() as conn:
        await conn.execute(text("SET LOCAL lock_timeout = '5s'"))
        first_id, upper_id = (
            await conn.execute(text(f"SELECT min(id), max(id) FROM {table}"))
        ).one()
    print(f"{table}: upper_id={upper_id}", flush=True)

    next_id = first_id
    updated = 0
    batches = 0
    while next_id is not None and next_id <= upper_id:
        async with engine.begin() as conn:
            await conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            result = await conn.execute(
                text(f"""
                    WITH batch AS (
                        SELECT id FROM {table}
                        WHERE id >= :next_id AND id <= :upper_id AND ulid IS NULL
                        ORDER BY id
                        LIMIT :batch_size
                        FOR UPDATE
                    )
                    UPDATE {table} AS target
                    -- NULL timestamps must fail the encoder's range check, not yield NULL ULIDs.
                    SET ulid = pioneer_ulid_encode(
                        coalesce(floor(extract(epoch FROM target.{timestamp_column}) * 1000), -1)
                        * power(2::numeric, 80) + target.id::numeric
                    )
                    FROM batch
                    WHERE target.id = batch.id AND target.ulid IS NULL
                    RETURNING target.id
                """),
                {"next_id": next_id, "upper_id": upper_id, "batch_size": batch_size},
            )
            ids = result.scalars().all()
        if not ids:
            break
        next_id = max(ids) + 1
        updated += len(ids)
        batches += 1
        print(
            f"{table}: batch={batches} committed={len(ids)} updated={updated} last_id={next_id - 1}",
            flush=True,
        )

    async with engine.begin() as conn:
        await conn.execute(text("SET LOCAL lock_timeout = '5s'"))
        remaining = await conn.scalar(text(f"SELECT count(*) FROM {table} WHERE ulid IS NULL"))
    print(
        f"{table}: updated={updated} batches={batches} remaining_null={remaining} "
        "(all IDs, snapshot)",
        flush=True,
    )
    return remaining


async def run(database_url: str, tables: tuple[str, ...], batch_size: int) -> int:
    engine = create_async_engine(database_url)
    try:
        remaining = 0
        for table in tables:
            remaining += await backfill_table(engine, table, batch_size)
        if remaining:
            print("NULLs remain: rerun the backfill; do not cut over.", flush=True)
            return 1
        print(
            "Selected tables have no NULL ULIDs at their count snapshots. Verify both before cutover."
        )
        return 0
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--table", choices=TABLES, help="default: both tables")
    parser.add_argument(
        "--batch-size", type=batch_size_arg, default=1000, help="1-10000 (default: 1000)"
    )
    args = parser.parse_args()
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        parser.error("DATABASE_URL is required (postgresql+asyncpg://...)")
    try:
        return asyncio.run(
            run(database_url, (args.table,) if args.table else TABLES, args.batch_size)
        )
    except SQLAlchemyError:
        print(
            "Backfill failed; the current transaction was rolled back. Earlier batches remain "
            "committed. Check schema/permissions/locks/timestamps and rerun; do not cut over.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
