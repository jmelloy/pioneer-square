#!/usr/bin/env python3
"""Export FastAPI's contract without starting the server or connecting to a database."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / "ios" / "openapi.json"


def render_schema() -> str:
    # This is an offline command: local credentials, .env files and dev-only routes must not leak in.
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    os.environ["DATABASE_URL"] = "postgresql+asyncpg://openapi:openapi@127.0.0.1:1/openapi"
    for name in ("DEBUG_TOKEN", "VITE_DEV_URL", "SENTRY_DSN"):
        os.environ[name] = ""
    sys.path.insert(0, str(ROOT / "backend"))
    from main import app

    return json.dumps(app.openapi(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail if the artifact is stale")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--swift", action="store_true", help="Also regenerate or check Swift types (requires macOS)"
    )
    args = parser.parse_args()
    if args.swift:
        if sys.platform != "darwin":
            parser.error("--swift requires macOS with Swift installed")
        if args.output.resolve() != DEFAULT_OUTPUT:
            parser.error("--swift requires the default --output")
    rendered = render_schema()
    if args.check:
        if not args.output.exists() or args.output.read_text(encoding="utf-8") != rendered:
            print(
                "OpenAPI artifact is stale; run python scripts/export_openapi.py", file=sys.stderr
            )
            return 1
        print(f"OpenAPI artifact is current: {args.output}")
    else:
        args.output.write_text(rendered, encoding="utf-8")
        print(f"Exported {args.output}")
    if args.swift:
        command = ["bash", str(ROOT / "ios/check-openapi.sh")]
        if args.check:
            command.append("--check")
        return subprocess.call(command)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
