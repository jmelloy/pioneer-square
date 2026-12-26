import importlib.util
import json
import stat
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/export_task_log_fixtures.py"
spec = importlib.util.spec_from_file_location("export_task_log_fixtures", SCRIPT)
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)


def test_export_pages_to_high_water_mark_and_protects_files(tmp_path, monkeypatch):
    monkeypatch.setattr(exporter, "PAGE_SIZE", 2)
    calls = []

    def fetch(sql):
        calls.append(sql)
        if "FROM tasks" in sql:
            return [{"id": "t-test", "tool": "pi", "max_log_id": 7}] if "t.tool='pi'" in sql else []
        ids = [7] if "AND id>3 " in sql else [1, 3]
        return [{"id": row_id, "line": "private output", "data": None} for row_id in ids]

    output = tmp_path / "fixtures"
    manifest = exporter.export_fixtures(output, fetch)
    assert manifest == [{"id": "t-test", "tool": "pi", "rows": 3}]
    assert [row["id"] for row in json.loads((output / "t-test.json").read_text())["logs"]] == [
        1,
        3,
        7,
    ]
    assert all("AND id<=7" in sql for sql in calls if "SELECT id," in sql)
    assert stat.S_IMODE(output.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in output.iterdir())
    with pytest.raises(ValueError, match="not overwritten"):
        exporter.export_fixtures(output, fetch)


def test_export_rejects_checkouts_and_unsafe_task_ids(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    monkeypatch.setattr(exporter, "ROOT", checkout)
    with pytest.raises(ValueError, match="outside the checkout"):
        exporter.export_fixtures(checkout / "fixtures", lambda _: [])
    with pytest.raises(ValueError, match="Invalid task ID"):
        exporter.export_fixtures(
            tmp_path / "private",
            lambda _: [{"id": "t-bad/../../secret", "tool": "pi", "max_log_id": 1}],
        )


def test_export_rejects_rows_outside_snapshot(tmp_path):
    def fetch(sql):
        if "FROM tasks" in sql:
            return [{"id": "t-test", "tool": "pi", "max_log_id": 2}]
        return [{"id": 3}]

    with pytest.raises(ValueError, match="outside the requested log snapshot"):
        exporter.export_fixtures(tmp_path / "private", fetch)


def test_export_does_not_follow_redirects():
    assert (
        exporter.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.com")
        is None
    )
