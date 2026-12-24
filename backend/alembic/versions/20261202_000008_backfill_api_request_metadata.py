"""Backfill request metadata only where inline database evidence is available.

Historical elapsed time uses completed_at - created_at and is labeled as an estimate.
Region and run IDs remain unknown. No S3 reads are performed by this migration.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261202_000008"
down_revision = "20261202_000007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            WITH sources AS (
                SELECT id, created_at, completed_at, stop_reason,
                       COALESCE(NULLIF(raw_response::jsonb #> '{metrics,latencyMs}', 'null'::jsonb),
                                response::jsonb #> '{metrics,latencyMs}') AS latency,
                       raw_response::jsonb #> '{ResponseMetadata,HTTPStatusCode}' AS status,
                       COALESCE(NULLIF(raw_response::jsonb #> '{Error,Code}', 'null'::jsonb),
                                NULLIF(raw_response::jsonb #> '{error,code}', 'null'::jsonb),
                                raw_response::jsonb #> '{error,type}') AS error,
                       (jsonb_typeof(raw_response::jsonb -> 'Error') = 'object'
                        OR jsonb_typeof(raw_response::jsonb -> 'error') = 'object') AS is_error,
                       (raw_request::jsonb ? 'modelId'
                        AND raw_request::jsonb ? 'messages') AS is_converse
                FROM api_request_log
            ), inferred AS (
                SELECT id,
                       CASE WHEN completed_at >= created_at
                            THEN EXTRACT(EPOCH FROM (completed_at - created_at)) * 1000
                       END AS elapsed_ms,
                       CASE WHEN jsonb_typeof(latency) = 'number' THEN
                           CASE WHEN latency::text::double precision >= 0
                                THEN latency::text::double precision END
                       END AS provider_latency_ms,
                       CASE WHEN status::text ~ '^[1-5][0-9]{2}$'
                            THEN status::text::integer END AS http_status,
                       CASE WHEN jsonb_typeof(error) = 'string'
                            THEN NULLIF(error #>> '{}', '') END AS error_code,
                       CASE WHEN is_error THEN 'error'
                            WHEN completed_at IS NOT NULL AND stop_reason IS NOT NULL
                            THEN 'success' END AS outcome,
                       CASE WHEN is_converse THEN 'bedrock' END AS provider,
                       CASE WHEN is_converse THEN 'Converse' END AS api_method
                FROM sources
            )
            UPDATE api_request_log AS log
            SET elapsed_ms_source = CASE
                    WHEN log.elapsed_ms IS NULL AND inferred.elapsed_ms IS NOT NULL
                    THEN 'timestamps' ELSE log.elapsed_ms_source END,
                elapsed_ms = COALESCE(log.elapsed_ms, inferred.elapsed_ms),
                provider_latency_ms = COALESCE(log.provider_latency_ms, inferred.provider_latency_ms),
                http_status = COALESCE(log.http_status, inferred.http_status),
                error_code = COALESCE(log.error_code, inferred.error_code),
                outcome = COALESCE(log.outcome, inferred.outcome),
                provider = COALESCE(log.provider, inferred.provider),
                api_method = COALESCE(log.api_method, inferred.api_method)
            FROM inferred
            WHERE log.id = inferred.id AND (
                (log.elapsed_ms IS NULL AND inferred.elapsed_ms IS NOT NULL)
                OR (log.provider_latency_ms IS NULL AND inferred.provider_latency_ms IS NOT NULL)
                OR (log.http_status IS NULL AND inferred.http_status IS NOT NULL)
                OR (log.error_code IS NULL AND inferred.error_code IS NOT NULL)
                OR (log.outcome IS NULL AND inferred.outcome IS NOT NULL)
                OR (log.provider IS NULL AND inferred.provider IS NOT NULL)
                OR (log.api_method IS NULL AND inferred.api_method IS NOT NULL)
            )
            """
        )
    )


def downgrade() -> None:
    # Inferred values cannot be distinguished from metadata captured live.
    pass
