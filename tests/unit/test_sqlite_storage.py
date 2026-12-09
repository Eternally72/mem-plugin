from datetime import UTC, datetime, timedelta

import pytest

from mem_plugin.bootstrap.container import create_note_service, create_scheduler, create_worker
from mem_plugin.config.settings import load_database_settings
from mem_plugin.engine.errors import MemoryNotFound
from mem_plugin.engine.models import AccessContext, Scope, SearchFilters


def test_local_memory_survives_reopen_and_cleanup_only_touches_the_current_scope(tmp_path):
    env = {
        "MEM_PLUGIN_DB_BACKEND": "sqlite",
        "MEM_PLUGIN_SQLITE_PATH": str(tmp_path / "sqlite" / "memory.sqlite3"),
        "DATABASE_URL": "postgresql://unit@localhost/test",
        "EMBEDDING_ENABLED": "false",
    }
    url = load_database_settings(environ=env).url
    first = AccessContext("owner", "agent", "run-a")
    second = AccessContext("owner", "agent", "run-b")

    with create_note_service(url, use_models=False, environ=env) as memory:
        a = memory.record(first, "第一阶段止损", scope=Scope.USER_GLOBAL, idempotency_key="stage-1")
        b = memory.record(
            second, "第二阶段止损", attributes={"stage": 2}, idempotency_key="stage-1"
        )
        assert a.id != b.id
        assert [node.id for node in memory.search(first, "止损")] == [a.id]
        assert not memory.forget(second, a.id)
        assert memory.forget_all(first) == 1

    with create_note_service(url, use_models=False, environ=env) as memory:
        with pytest.raises(MemoryNotFound):
            memory.get(first, a.id)
        assert memory.get(second, b.id).content == "第二阶段止损"
        results = memory.recall(
            second, "止损", 5, SearchFilters(attributes={"stage": 2}), "keyword"
        )
        assert [result.node.id for result in results.hits] == [b.id]


def test_sqlite_scheduler_and_worker_share_lifecycle_jobs(tmp_path):
    env = {
        "MEM_PLUGIN_SQLITE_PATH": str(tmp_path / "memory.sqlite3"),
        "EMBEDDING_ENABLED": "false",
        "CONSOLIDATION_ENABLED": "false",
        "ARCHIVE_DIR": str(tmp_path / "archive"),
    }
    url = load_database_settings(environ=env).url
    access = AccessContext("personal-user", "personal-agent")
    with create_note_service(url, use_models=False, environ=env) as memory:
        original = memory.record(
            access, "temporary plan", valid_until=datetime.now(UTC) - timedelta(days=1)
        )
    with create_scheduler(url, environ=env) as scheduler:
        assert scheduler.run_once(force=True) == 1
    with create_worker(url, environ=env) as worker:
        assert worker.run_once() == "completed"
        assert worker.run_once() is None
    with create_note_service(url, use_models=False, environ=env) as memory:
        assert memory.get(access, original.id).lifecycle_status == "stale"
