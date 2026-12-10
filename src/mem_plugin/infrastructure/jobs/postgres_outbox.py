"""Append tasks in the same connection and transaction as the node write."""

from uuid import uuid4

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from mem_plugin.engine.errors import MemoryStorageError
from mem_plugin.engine.models import AccessContext, ClaimedTask, MemoryTask
from mem_plugin.infrastructure.persistence.sql import add_interval, array_rows
from mem_plugin.observability.context import current_trace
from mem_plugin.observability.models import TraceContext

EXCLUDED_TEST_NAMESPACE_PREFIX = "test_run_"


class OutboxRepository:
    def __init__(
        self, connection: Connection, access: AccessContext, *, embedding_enabled: bool = True
    ):
        self.connection, self.access = connection, access
        self.embedding_enabled = embedding_enabled

    def append(self, task: MemoryTask) -> bool:
        if not self.embedding_enabled and task.event_type == "embedding.requested":
            return False
        trace = current_trace.get()
        if task.event_type == "consolidation.refresh":
            self.connection.execute(
                text("""UPDATE outbox_events SET status='completed',
                completed_at=now(),last_error='superseded generation'
                WHERE user_id=:user AND namespace=:ns AND node_id=:node
                AND event_type=:event AND generation<:generation AND status='pending'"""),
                {
                    "user": self.access.user_id,
                    "ns": self.access.namespace,
                    "node": task.node_id,
                    "event": task.event_type,
                    "generation": task.generation,
                },
            )
        statement = text("""INSERT INTO outbox_events
            (id,user_id,namespace,node_id,node_version,event_type,payload,agent_id,authorized_domains,
             trace_id,parent_span_id,correlation_id,generation)
            VALUES (:id,:user_id,:namespace,:node,:version,:event_type,
                    :payload,:agent,:domains,:trace,:parent,:correlation,:generation)
            ON CONFLICT (user_id,namespace,node_id,node_version,event_type,generation)
            DO NOTHING""").bindparams(
            bindparam("payload", type_=JSONB), bindparam("domains", type_=JSONB)
        )
        result = self.connection.execute(
            statement,
            {
                "id": task.id,
                "event_type": task.event_type,
                "generation": task.generation,
                "user_id": self.access.user_id,
                "namespace": self.access.namespace,
                "node": task.node_id,
                "agent": self.access.agent_id,
                "domains": sorted(self.access.domains),
                "version": task.node_version,
                "payload": {
                    "node_id": str(task.node_id),
                    "version": task.node_version,
                    "content_hash": task.content_hash,
                },
                "trace": task.trace_id,
                "parent": task.parent_span_id,
                "correlation": trace.correlation_id if trace else task.trace_id,
            },
        )
        return result.rowcount == 1

    def _lease(self, task: ClaimedTask) -> dict[str, object]:
        return {
            "id": task.id,
            "token": task.lease_token,
            "user": self.access.user_id,
            "namespace": self.access.namespace,
        }

    def lock_claim(self, task: ClaimedTask) -> bool:
        lock = "" if self.connection.dialect.name == "sqlite" else "FOR UPDATE"
        return (
            self.connection.execute(
                text(f"""SELECT id FROM outbox_events
            WHERE id=:id AND user_id=:user AND namespace=:namespace
              AND status='running' AND lease_token=:token AND locked_until>clock_timestamp()
            {lock}"""),
                self._lease(task),
            ).first()
            is not None
        )

    def complete(self, task: ClaimedTask) -> bool:
        return (
            self.connection.execute(
                text("""UPDATE outbox_events SET status='completed',
            completed_at=now(),applied_at=COALESCE(applied_at,clock_timestamp()),
            locked_until=NULL,locked_by=NULL,lease_token=NULL,last_error=NULL
            WHERE id=:id AND user_id=:user AND namespace=:namespace AND status='running'
                AND lease_token=:token AND locked_until>clock_timestamp()"""),
                self._lease(task),
            ).rowcount
            == 1
        )

    def was_applied(self, task: ClaimedTask) -> bool:
        return bool(
            self.connection.execute(
                text("""SELECT applied_at IS NOT NULL
            FROM outbox_events WHERE id=:id AND user_id=:user AND namespace=:namespace"""),
                self._lease(task),
            ).scalar_one()
        )

    def fail(self, task: ClaimedTask, error_type: str, retry_delay: float | None) -> bool:
        available_at = add_interval(
            "clock_timestamp()", ":delay", self.connection.dialect.name == "sqlite"
        )
        return (
            self.connection.execute(
                text(f"""UPDATE outbox_events SET status=:status,
            available_at={available_at},
            last_error=:error,locked_until=NULL,locked_by=NULL,lease_token=NULL
            WHERE id=:id AND user_id=:user AND namespace=:namespace AND status='running'
                AND lease_token=:token AND locked_until>clock_timestamp()"""),
                {
                    **self._lease(task),
                    "status": "failed" if retry_delay is None else "pending",
                    "delay": retry_delay or 0,
                    "error": error_type,
                },
            ).rowcount
            == 1
        )


class PostgresTaskQueue:
    """Claim in a short transaction; no connection is held during model requests."""

    def __init__(
        self,
        engine: Engine,
        *,
        access: AccessContext | None = None,
        exclude_test_runs: bool = False,
    ):
        self.engine = engine
        self.access, self.exclude_test_runs = access, exclude_test_runs

    def claim(
        self,
        worker_id: str,
        lease_seconds: float,
        event_types: tuple[str, ...] = ("embedding.requested",),
    ) -> ClaimedTask | None:
        try:
            return self._claim(worker_id, lease_seconds, event_types)
        except SQLAlchemyError:
            raise MemoryStorageError("task storage operation failed") from None

    def _claim(
        self, worker_id: str, lease_seconds: float, event_types: tuple[str, ...]
    ) -> ClaimedTask | None:
        with self.engine.begin() as connection:
            sqlite = connection.dialect.name == "sqlite"
            event_types_sql = array_rows("types", "text", sqlite)
            lock = "" if sqlite else "FOR UPDATE SKIP LOCKED"
            locked_until = add_interval("clock_timestamp()", ":lease", sqlite)
            row = (
                connection.execute(
                    text(f"""WITH candidate AS (
                SELECT id FROM outbox_events WHERE event_type IN ({event_types_sql})
                AND (:all_scopes OR (user_id=:user AND namespace=:ns AND agent_id=:agent))
                AND (NOT :exclude_test OR substr(namespace,1,:prefix_length)<>:prefix) AND (
                    (status='pending' AND available_at<=clock_timestamp()) OR
                    (status='running' AND locked_until<=clock_timestamp()))
                ORDER BY available_at,created_at,id {lock} LIMIT 1)
                UPDATE outbox_events SET status='running',attempts=attempts+1,
                    locked_by=:worker,locked_until={locked_until},
                    lease_token=:token
                WHERE id IN (SELECT id FROM candidate) RETURNING *"""),
                    {
                        "worker": worker_id,
                        "lease": lease_seconds,
                        "token": uuid4(),
                        "types": list(event_types),
                        "all_scopes": self.access is None,
                        "user": self.access.user_id if self.access else "",
                        "ns": self.access.namespace if self.access else "",
                        "agent": self.access.agent_id if self.access else "",
                        "exclude_test": self.exclude_test_runs,
                        "prefix_length": len(EXCLUDED_TEST_NAMESPACE_PREFIX),
                        "prefix": EXCLUDED_TEST_NAMESPACE_PREFIX,
                    },
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        payload = row["payload"]
        return ClaimedTask(
            row["id"],
            AccessContext(
                row["user_id"],
                row["agent_id"],
                row["namespace"],
                frozenset(row["authorized_domains"]),
            ),
            row["node_id"],
            row["node_version"],
            payload["content_hash"],
            TraceContext(row["trace_id"], row["parent_span_id"], None, row["correlation_id"]),
            row["lease_token"],
            row["attempts"],
            row["event_type"],
            row["generation"],
        )
