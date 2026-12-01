"""The entity binding migration tolerates an existing surrogate ID column."""

import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest
import sqlalchemy as sa


@pytest.mark.parametrize("has_id", [False, True])
def test_entity_bindings_migration_handles_existing_id(monkeypatch, has_id):
    path = (
        Path(__file__).parents[1]
        / "alembic/versions/20261130_000000_conversation_entity_bindings.py"
    )
    spec = importlib.util.spec_from_file_location("entity_bindings_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            columns = (
                "id INTEGER, task_id TEXT, CONSTRAINT conversation_tasks_pkey PRIMARY KEY (id)"
                if has_id
                else "conversation_id INTEGER, task_id TEXT, "
                "CONSTRAINT pk_conversation_tasks PRIMARY KEY (conversation_id, task_id)"
            )
            connection.execute(sa.text(f"CREATE TABLE conversation_tasks ({columns})"))
            operations = Mock()
            operations.get_bind.return_value = connection
            monkeypatch.setattr(migration, "op", operations)

            migration.upgrade()

            added_columns = [call.args[1].name for call in operations.add_column.call_args_list]
            assert added_columns == ([] if has_id else ["id"]) + [
                "pr_number",
                "issue_number",
                "repo",
                "last_message_at",
                "archived_at",
            ]
            if has_id:
                operations.drop_constraint.assert_not_called()
                operations.create_primary_key.assert_not_called()
            else:
                operations.drop_constraint.assert_called_once_with(
                    "pk_conversation_tasks", "conversation_tasks", type_="primary"
                )
                operations.create_primary_key.assert_called_once_with(
                    "pk_conversation_tasks", "conversation_tasks", ["id"]
                )
    finally:
        engine.dispose()
