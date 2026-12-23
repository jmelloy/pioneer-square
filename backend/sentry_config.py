"""Optional backend monitoring, configured after loading .env."""

from __future__ import annotations

import os

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration


def init_sentry() -> None:
    dsn = os.environ.get("SENTRY_DSN")
    if not dsn:
        return

    environment = os.environ.get("SENTRY_ENVIRONMENT") or "production"
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        release=os.environ.get("SENTRY_RELEASE"),
        traces_sample_rate=1.0 if environment == "development" else 0.1,
        max_request_body_size="never",
        data_collection={
            "user_info": False,
            "http_headers": {"request": {"mode": "off"}},
            "cookies": {"mode": "off"},
            "url_query_params": {"mode": "off"},
            "http_bodies": [],
            "stack_frame_variables": False,
            "database_query_data": False,
            "gen_ai": {"inputs": False, "outputs": False},
            "mcp": {"inputs": False, "outputs": False},
            "graphql": {"document": False, "variables": False},
            "queues": False,
        },
        # Existing logs contain user/LLM content; export only explicit SDK logs.
        integrations=[LoggingIntegration(level=None, event_level=None, breadcrumb_level=None)],
        max_breadcrumbs=0,
    )
    # Exception messages and URL paths can still contain sensitive application data.
    sentry_sdk.logger.info("Backend Sentry monitoring initialized")
