#!/usr/bin/env python3
"""Download private Claude/Pi task-log fixtures using read-only /debug/query."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
PAGE_SIZE = 500


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward the operator credential to a redirect target.


def query(backend_url: str, token: str, sql: str) -> list[dict]:
    request = urllib.request.Request(
        f"{backend_url.rstrip('/')}/debug/query",
        data=json.dumps({"sql": sql}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    with urllib.request.build_opener(NoRedirect).open(request, timeout=60) as response:
        rows = json.load(response)
    if not isinstance(rows, list):
        raise ValueError("Expected a list of rows from /debug/query")
    return rows


def write_json(directory: Path, name: str, value: object) -> None:
    path = directory / name
    with path.open("x", encoding="utf-8") as output:
        json.dump(value, output, ensure_ascii=False)
    path.chmod(0o600)


def export_fixtures(directory: Path, fetch, count: int = 10) -> list[dict]:
    directory = directory.resolve()
    if directory.is_relative_to(ROOT):
        raise ValueError("Production fixtures must be stored outside the checkout")
    if not 1 <= count <= 50:
        raise ValueError("Task count must be between 1 and 50 per runner")
    if directory.exists() and any(directory.iterdir()):
        raise ValueError(
            "Use a new or empty fixture directory; existing exports are not overwritten"
        )
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    tasks = []
    for tool in ("claude", "pi"):
        tasks.extend(
            fetch(
                "SELECT t.id,t.tool,t.state,t.task_type,t.created_at,"
                "(SELECT max(l.id) FROM task_logs l WHERE l.task_id=t.id) AS max_log_id "
                f"FROM tasks t WHERE t.tool='{tool}' "
                "AND EXISTS (SELECT 1 FROM task_logs l WHERE l.task_id=t.id) "
                f"ORDER BY t.created_at DESC,t.id DESC LIMIT {count}"
            )
        )
    write_json(directory, "tasks.json", tasks)
    manifest = []
    for task in tasks:
        task_id, high_water = task["id"], task["max_log_id"]
        if not isinstance(task_id, str) or not re.fullmatch(r"t-[a-z0-9-]+", task_id):
            raise ValueError("Invalid task ID returned by the backend")
        if not isinstance(high_water, str) or not re.fullmatch(
            r"[0-7][0-9A-HJKMNP-TV-Z]{25}", high_water
        ):
            raise ValueError("Invalid log high-water mark returned by the backend")
        rows, after = [], ""
        while True:
            page = fetch(
                "SELECT id,timestamp,line,level,data FROM task_logs "
                f"WHERE task_id='{task_id}' AND id>'{after}' AND id<='{high_water}' "
                f"ORDER BY id LIMIT {PAGE_SIZE}"
            )
            if any(
                not isinstance(row["id"], str)
                or not re.fullmatch(r"[0-7][0-9A-HJKMNP-TV-Z]{25}", row["id"])
                or not after < row["id"] <= high_water
                for row in page
            ):
                raise ValueError("Backend returned rows outside the requested log snapshot")
            if any(a["id"] >= b["id"] for a, b in zip(page, page[1:], strict=False)):
                raise ValueError("Backend returned unordered log IDs")
            rows.extend(page)
            if len(page) < PAGE_SIZE:
                break
            after = page[-1]["id"]
        write_json(directory, f"{task_id}.json", {"task": task, "logs": rows})
        manifest.append({"id": task_id, "tool": task["tool"], "rows": len(rows)})
    write_json(directory, "manifest.json", manifest)
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New private directory outside the checkout")
    parser.add_argument("--count", type=int, default=10, help="Tasks per runner (default: 10)")
    parser.add_argument(
        "--backend-url",
        default=os.environ.get("PIONEER_BACKEND_URL", "https://pioneer-square.melloy.life"),
    )
    args = parser.parse_args()
    url = urlsplit(args.backend_url)
    if (
        not (
            url.scheme == "https"
            or (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})
        )
        or url.username
        or url.password
    ):
        parser.error("Use HTTPS, or HTTP on localhost, without credentials in the URL")
    token = os.environ.get("DEBUG_TOKEN")
    if not token:
        parser.error("Set DEBUG_TOKEN in the environment; do not pass it on the command line")
    os.umask(0o077)
    try:
        manifest = export_fixtures(
            args.output, lambda sql: query(args.backend_url, token, sql), args.count
        )
    except urllib.error.HTTPError as exc:
        print(f"Export failed: HTTP {exc.code} (response body omitted)", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError) as exc:
        print(f"Export failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"Saved {len(manifest)} tasks / {sum(t['rows'] for t in manifest)} rows to {args.output.resolve()}"
    )
    print("Private production data: do not commit fixtures, screenshots, or authenticated URLs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
