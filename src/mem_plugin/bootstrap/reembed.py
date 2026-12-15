"""Queue current notes in one namespace that lack the configured model's vector."""

import argparse
import json
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from mem_plugin.config.settings import (
    ConfigurationError,
    load_database_settings,
    load_embedding_settings,
    load_environment,
)
from mem_plugin.engine.errors import MemoryStorageError
from mem_plugin.engine.models import AccessContext, MemoryTask
from mem_plugin.engine.policies import embedding_hash
from mem_plugin.infrastructure.jobs.postgres_outbox import (
    EXCLUDED_TEST_NAMESPACE_PREFIX,
    OutboxRepository,
)
from mem_plugin.infrastructure.persistence.database import open_database
from mem_plugin.infrastructure.persistence.sql import content_hash


def _queue(connection, namespace, model, dimension, limit):
    sqlite = connection.dialect.name == "sqlite"
    lock = "" if sqlite else "FOR UPDATE OF n SKIP LOCKED"
    fingerprint = content_hash("n.content", sqlite)
    task_scope = """
        o.user_id=n.user_id AND o.namespace=n.namespace AND o.node_id=n.id
        AND o.node_version=n.version AND o.event_type='embedding.requested'
    """
    notes = connection.execute(
        text(f"""SELECT n.id,n.version,n.content,n.user_id,n.namespace,n.agent_id,n.domain,
               (SELECT COALESCE(MAX(o.generation),0)+1 FROM outbox_events o
                WHERE {task_scope}) AS generation
            FROM memory_nodes n WHERE n.namespace=:namespace AND n.lifecycle_status='active'
            AND NOT EXISTS (
                SELECT 1 FROM memory_embeddings e WHERE e.user_id=n.user_id
                AND e.namespace=n.namespace AND e.node_id=n.id AND e.node_version=n.version
                AND e.embedding_model=:model AND e.embedding_dimension=:dimension
                AND e.content_hash={fingerprint}
            )
            AND NOT EXISTS (
                SELECT 1 FROM outbox_events o WHERE {task_scope}
                AND o.status IN ('pending','running')
            )
            ORDER BY n.id LIMIT :limit {lock}"""),
        {"namespace": namespace, "model": model, "dimension": dimension, "limit": limit},
    ).all()
    queued = 0
    for note in notes:
        access = AccessContext(
            note.user_id, note.agent_id, note.namespace, frozenset({note.domain})
        )
        inserted = OutboxRepository(connection, access).append(
            MemoryTask(
                uuid4(),
                note.id,
                note.version,
                embedding_hash(note.content),
                uuid4(),
                uuid4(),
                generation=note.generation,
            )
        )
        if not inserted:
            continue
        connection.execute(
            text("""UPDATE memory_nodes SET embedding_status='pending'
                WHERE id=:id AND version=:version"""),
            {"id": note.id, "version": note.version},
        )
        queued += 1
    return queued


def main(argv=None, *, environ=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True, help="Database namespace to re-embed")
    parser.add_argument("--limit", type=int, default=100, help="Maximum notes to queue per call")
    args = parser.parse_args(argv)
    if not args.namespace.strip() or not 1 <= args.limit <= 10000:
        parser.error("namespace must be nonempty and limit must be 1..10000")
    if args.namespace.startswith(EXCLUDED_TEST_NAMESPACE_PREFIX):
        parser.error("the worker does not process legacy test_run_ namespaces")
    try:
        env = load_environment(environ=environ)
        embedding = load_embedding_settings(environ=env)
        if not embedding.configured:
            raise ConfigurationError("enable and configure the embedding backend first")
        database = open_database(load_database_settings(environ=env).url)
        try:
            database.check_schema()
            with database.engine.begin() as connection:
                queued = _queue(
                    connection, args.namespace, embedding.model, embedding.dimension, args.limit
                )
        finally:
            database.close()
    except (ConfigurationError, MemoryStorageError) as exc:
        parser.exit(1, str(exc) + "\n")
    except SQLAlchemyError:
        parser.exit(1, "unable to queue embedding jobs\n")
    print(
        json.dumps({"queued": queued, "model": embedding.model, "dimension": embedding.dimension})
    )
