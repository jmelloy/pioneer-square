"""The obsolete SQLite importer must not partially write into a ULID database."""

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/migrate_sqlite_to_postgres.py"
spec = importlib.util.spec_from_file_location("migrate_sqlite_to_postgres", SCRIPT)
importer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(importer)


def test_legacy_import_rejects_ulid_schema_before_writing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        "sys.argv",
        [
            str(SCRIPT),
            "--sqlite-path",
            str(tmp_path / "old.db"),
            "--postgres-url",
            "postgresql://test",
        ],
    )
    pg = MagicMock()
    cursor = pg.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ("character varying",)
    monkeypatch.setattr(importer.psycopg2, "connect", lambda _: pg)

    assert importer.main() == 1
    assert "Import into a pre-ULID database first" in capsys.readouterr().err
    assert cursor.execute.call_count == 1
    assert cursor.execute.call_args.args[0].startswith("SELECT data_type")
    pg.commit.assert_not_called()
    pg.close.assert_called_once()
