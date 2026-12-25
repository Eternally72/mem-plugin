import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from mem_plugin.bootstrap.api import main
from mem_plugin.bootstrap.worker import main as worker_main


@pytest.mark.parametrize(
    "overrides",
    [
        {"MEM_PLUGIN_PORT": "0"},
        {"MEM_PLUGIN_MCP_TOKEN": ""},
        {"MEM_PLUGIN_DB_BACKEND": "postgresql", "DATABASE_URL": ""},
    ],
)
def test_invalid_configuration_never_opens_a_database(tmp_path, monkeypatch, overrides):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql://unit@localhost/test")
    monkeypatch.setenv("MEM_PLUGIN_MCP_TOKEN", "unit-token-" * 4)
    for key, value in overrides.items():
        monkeypatch.setenv(key, value)
    factory = Mock()
    monkeypatch.setattr("mem_plugin.bootstrap.api.create_note_service", factory)
    with pytest.raises(SystemExit) as error:
        main([])
    assert error.value.code == 2
    factory.assert_not_called()


def test_core_imports_without_frameworks_or_drivers():
    source = Path(__file__).resolve().parents[2] / "src"
    script = """
import sys
sys.path.insert(0, sys.argv[1])
from mem_plugin.engine.api import NoteAPI
from mem_plugin.engine.services.notes import NoteService
assert not any(name in sys.modules for name in ('fastmcp','pydantic','sqlalchemy','psycopg'))
assert not any(name.startswith('mem_plugin.infrastructure') for name in sys.modules)
"""
    subprocess.run(
        [sys.executable, "-S", "-c", script, str(source)],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_missing_dependencies_have_actionable_error():
    source = Path(__file__).resolve().parents[2] / "src"
    script = (
        "import sys; sys.path.insert(0,sys.argv[1]); "
        "from mem_plugin.bootstrap.api import main; main([])"
    )
    result = subprocess.run(
        [sys.executable, "-S", "-c", script, str(source)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert "uv sync --extra mcp --extra sqlite" in result.stderr


@pytest.mark.parametrize(
    "group,expected",
    [
        (
            None,
            {
                "embedding.requested",
                "graph.requested",
                "consolidation.requested",
                "consolidation.refresh",
                "lifecycle.maintain",
            },
        ),
        ("embedding", {"embedding.requested"}),
        (
            "maintenance",
            {
                "graph.requested",
                "consolidation.requested",
                "consolidation.refresh",
                "lifecycle.maintain",
            },
        ),
    ],
)
@pytest.mark.parametrize("architecture", ["session", "legacy"])
def test_worker_claims_only_its_task_group(monkeypatch, group, expected, architecture):
    if architecture == "session":
        expected = expected & {"embedding.requested", "lifecycle.maintain"}
    env = {
        "MEM_PLUGIN_MEMORY_ARCHITECTURE": architecture,
        "DATABASE_URL": "postgresql://unit@localhost/test",
        "EMBEDDING_API_KEY": "test-embedding",
        "DEEPSEEK_LLM_API_KEY": "test-chat",
    }
    database = Mock()
    queue = Mock()
    queue.claim.return_value = None
    monkeypatch.setattr(
        "mem_plugin.infrastructure.persistence.postgres.database.Database",
        Mock(return_value=database),
    )
    monkeypatch.setattr(
        "mem_plugin.infrastructure.jobs.postgres_outbox.PostgresTaskQueue", Mock(return_value=queue)
    )

    args = ["--once"]
    if group is not None:
        args.extend(["--task-group", group])
    worker_main(args, environ=env)

    queue.claim.assert_called_once()
    assert set(queue.claim.call_args.args[2]) == expected
    database.close.assert_called_once()


def test_disabled_embeddings_skip_writes_to_the_embedding_queue():
    from mem_plugin.infrastructure.jobs.postgres_outbox import OutboxRepository

    connection = Mock()
    outbox = OutboxRepository(connection, Mock(), embedding_enabled=False)
    outbox.append(Mock(event_type="embedding.requested"))
    connection.execute.assert_not_called()


@pytest.mark.parametrize("architecture", ["session", "legacy"])
def test_disabled_embeddings_keep_maintenance_handlers(monkeypatch, architecture):
    env = {
        "MEM_PLUGIN_MEMORY_ARCHITECTURE": architecture,
        "DATABASE_URL": "postgresql://unit@localhost/test",
        "EMBEDDING_ENABLED": "false",
        "EMBEDDING_API_KEY": "test-embedding",
        "DEEPSEEK_LLM_API_KEY": "test-chat",
    }
    database = Mock()
    queue = Mock()
    queue.claim.return_value = None
    monkeypatch.setattr(
        "mem_plugin.infrastructure.persistence.postgres.database.Database",
        Mock(return_value=database),
    )
    monkeypatch.setattr(
        "mem_plugin.infrastructure.jobs.postgres_outbox.PostgresTaskQueue", Mock(return_value=queue)
    )
    worker_main(["--once"], environ=env)
    assert set(queue.claim.call_args.args[2]) == (
        {"lifecycle.maintain"}
        if architecture == "session"
        else {
            "consolidation.requested",
            "consolidation.refresh",
            "lifecycle.maintain",
        }
    )
