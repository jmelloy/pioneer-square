"""Backfill labels timestamp estimates without inventing provider timings or run IDs."""

import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path

import sqlalchemy as sa
from _test_config import TEST_DATABASE_URL
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.engine.url import make_url


def test_metadata_schema_and_backfill():
    migrations = []
    for name in (
        "20261202_000007_api_request_metadata",
        "20261202_000008_backfill_api_request_metadata",
    ):
        path = Path(__file__).parents[1] / "alembic/versions" / f"{name}.py"
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        migrations.append(module)
    schema, backfill = migrations
    engine = sa.create_engine(make_url(TEST_DATABASE_URL).set(drivername="postgresql+psycopg2"))
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("""
                CREATE TEMP TABLE api_request_log (
                    id INTEGER PRIMARY KEY, raw_request JSON, raw_response JSON, response JSON,
                    created_at TIMESTAMPTZ, completed_at TIMESTAMPTZ, stop_reason TEXT
                ) ON COMMIT DROP
            """)
            )
            with Operations.context(MigrationContext.configure(connection)):
                schema.upgrade()
                bodies = [
                    (
                        {"modelId": "kimi", "messages": []},
                        {
                            "metrics": {"latencyMs": 123},
                            "ResponseMetadata": {"HTTPStatusCode": 200},
                        },
                        None,
                    ),
                    (None, None, {"metrics": {"latencyMs": 42}}),
                    (
                        None,
                        {
                            "Error": {"Code": "ThrottlingException"},
                            "ResponseMetadata": {"HTTPStatusCode": 429},
                        },
                        None,
                    ),
                    (None, None, None),
                    (
                        None,
                        {
                            "metrics": {"latencyMs": "unknown"},
                            "ResponseMetadata": {"HTTPStatusCode": 0},
                        },
                        None,
                    ),
                    (None, {"metrics": {"latencyMs": -1}}, None),
                    (None, {"metrics": {"latencyMs": 17}}, None),
                    (
                        None,
                        {
                            "metrics": {"latencyMs": None},
                            "error": {"code": None, "type": "rate_limit"},
                        },
                        {"metrics": {"latencyMs": 77}},
                    ),
                    (None, None, None),
                ]
                for i, (raw_request, raw_response, response) in enumerate(bodies, 1):
                    connection.execute(
                        sa.text("""
                        INSERT INTO api_request_log
                            (id, raw_request, raw_response, response, created_at, completed_at, stop_reason)
                        VALUES (:id, CAST(:request AS JSON), CAST(:raw AS JSON), CAST(:response AS JSON),
                                :created, :completed, :stop_reason)
                    """),
                        {
                            "id": i,
                            "request": json.dumps(raw_request),
                            "raw": json.dumps(raw_response),
                            "response": json.dumps(response),
                            "created": datetime(2025, 12, 31, 23, 59, 59, 750000, tzinfo=UTC),
                            "completed": (
                                datetime(2024, 1, 1, tzinfo=UTC)
                                if i == 9
                                else datetime(2026, 1, 1, tzinfo=UTC)
                                if i in (1, 2, 4, 7)
                                else None
                            ),
                            "stop_reason": "end_turn" if i in (1, 2, 7, 9) else None,
                        },
                    )
                connection.execute(
                    sa.text("""
                    UPDATE api_request_log SET provider='existing', api_method='existing',
                        provider_latency_ms=999, elapsed_ms=88, elapsed_ms_source='monotonic', region='us-west-2',
                        foreman_run_id='fr-existing', outcome='timeout', error_code='existing',
                        http_status=503 WHERE id=7
                """)
                )
                backfill.upgrade()
                backfill.upgrade()
                backfill.downgrade()
                rows = {
                    row["id"]: row
                    for row in connection.execute(
                        sa.text("SELECT * FROM api_request_log")
                    ).mappings()
                }
                assert rows[1]["provider"] == "bedrock"
                assert rows[1]["api_method"] == "Converse"
                assert rows[1]["provider_latency_ms"] == 123
                assert rows[1]["http_status"] == 200
                assert rows[1]["outcome"] == rows[2]["outcome"] == "success"
                assert rows[2]["provider_latency_ms"] == 42
                assert rows[2]["provider"] is None
                assert rows[3]["outcome"] == "error"
                assert rows[3]["error_code"] == "ThrottlingException"
                assert rows[3]["http_status"] == 429
                assert rows[4]["outcome"] is None
                assert rows[5]["provider_latency_ms"] is None
                assert rows[5]["http_status"] is None
                assert rows[6]["provider_latency_ms"] is None
                assert rows[7]["provider_latency_ms"] == 999
                assert rows[7]["provider"] == rows[7]["api_method"] == "existing"
                assert rows[7]["outcome"] == "timeout"
                assert rows[7]["error_code"] == "existing"
                assert rows[7]["http_status"] == 503
                assert rows[8]["provider_latency_ms"] == 77
                assert rows[8]["error_code"] == "rate_limit"
                for i, row in rows.items():
                    if i != 7:
                        assert row["elapsed_ms"] == (250 if i in (1, 2, 4) else None)
                        assert row["elapsed_ms_source"] == (
                            "timestamps" if i in (1, 2, 4) else None
                        )
                        assert row["foreman_run_id"] is None
                        assert row["region"] is None
                assert rows[7]["elapsed_ms"] == 88
                assert rows[7]["elapsed_ms_source"] == "monotonic"
                schema.downgrade()
            assert (
                connection.execute(sa.text("SELECT count(*) FROM api_request_log")).scalar_one()
                == 9
            )
    finally:
        engine.dispose()
