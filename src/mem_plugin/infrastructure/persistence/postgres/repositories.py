"""Transaction-bound SQL adapters; all reads are scoped before returning rows."""

from dataclasses import asdict
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Connection

from mem_plugin.engine.errors import MemoryAccessDenied, MemoryConflict
from mem_plugin.engine.models import (
    AccessContext,
    MemoryNode,
    MemoryVersion,
    Scope,
    SearchFilters,
    SemanticRelation,
)
from mem_plugin.infrastructure.persistence.sql import array_rows, content_hash
from mem_plugin.infrastructure.search.lexical import normalize
from mem_plugin.infrastructure.search.postgres_search import (
    alias_rows,
    bind_filters,
    filter_sql,
    lexical_rows,
)


def parameters(access: AccessContext) -> dict[str, object]:
    return {
        "user_id": access.user_id,
        "namespace": access.namespace,
        "agent_id": access.agent_id,
        "domains": list(access.domains),
    }


def visibility(connection: Connection) -> str:
    domains = array_rows("domains", "text", connection.dialect.name == "sqlite")
    return f"""user_id=:user_id AND namespace=:namespace AND (
        scope='user_global' OR (scope='agent_private' AND agent_id=:agent_id)
        OR (scope='domain_shared' AND domain IN ({domains})))"""


def _node(row) -> MemoryNode:
    values = dict(row)
    values.pop("node_kind")
    values.pop("search_vector", None)
    return MemoryNode(**values)


class NodeRepository:
    def __init__(
        self,
        connection: Connection,
        access: AccessContext,
        embedding_model: str = "qwen3.7-text-embedding-flash",
        embedding_dimension: int = 1024,
    ):
        self.connection = connection
        self.access = access
        self.sqlite = connection.dialect.name == "sqlite"
        self.visible = visibility(connection)
        self.ids_sql = array_rows("ids", "uuid", self.sqlite)
        self.embedding_model, self.embedding_dimension = embedding_model, embedding_dimension

    def ids(self, limit: int) -> tuple[UUID, ...]:
        return tuple(
            self.connection.execute(
                text(f"""SELECT id FROM memory_nodes WHERE {self.visible}
                ORDER BY level,id LIMIT :limit"""),
                {**parameters(self.access), "limit": limit},
            ).scalars()
        )

    def insert(self, node: MemoryNode) -> MemoryNode:
        if (node.user_id, node.namespace, node.agent_id) != (
            self.access.user_id,
            self.access.namespace,
            self.access.agent_id,
        ):
            raise MemoryAccessDenied("node ownership does not match trusted context")
        if node.scope == Scope.DOMAIN_SHARED and node.domain not in self.access.domains:
            raise MemoryAccessDenied("domain is not authorized")
        values = asdict(node)
        values["scope"] = str(node.scope)
        values["node_kind"] = node.node_kind
        columns = ", ".join(values)
        placeholders = ", ".join(f":{key}" for key in values)
        conflict_target = (
            "(user_id,namespace,agent_id,idempotency_key)"
            if self.sqlite
            else "ON CONSTRAINT memory_request_unique"
        )
        statement = text(
            f"INSERT INTO memory_nodes ({columns}) VALUES ({placeholders}) "
            f"ON CONFLICT {conflict_target} DO NOTHING RETURNING *"
        )
        statement = statement.bindparams(
            *(bindparam(key, type_=JSONB) for key in ("attributes", "domain_payload", "source_ref"))
        )
        row = self.connection.execute(statement, values).mappings().first()
        if row is None:
            row = (
                self.connection.execute(
                    text(
                        f"SELECT * FROM memory_nodes WHERE {self.visible} "
                        "AND agent_id=:agent_id AND idempotency_key=:key"
                    ),
                    {**parameters(self.access), "key": node.idempotency_key},
                )
                .mappings()
                .first()
            )
            if row is None:
                raise MemoryConflict("idempotency request is not visible")
        return _node(row)

    def get(self, node_id: UUID, *, lock: bool = False) -> MemoryNode | None:
        suffix = " FOR UPDATE" if lock and not self.sqlite else ""
        row = (
            self.connection.execute(
                text(f"SELECT * FROM memory_nodes WHERE {self.visible} AND id=:id{suffix}"),
                {**parameters(self.access), "id": node_id},
            )
            .mappings()
            .first()
        )
        return _node(row) if row is not None else None

    def publish(self, node: MemoryNode, expected_version: int) -> None:
        fingerprint = content_hash(":content", self.sqlite)
        result = self.connection.execute(
            text(f"""UPDATE memory_nodes SET content=:content,
            version=:new_version, updated_at=:updated_at,is_dirty=false,
            last_confirmed_at=NULL,
            confidence=:confidence,lifecycle_status=:lifecycle,
            consolidation_hash=:fingerprint,
            embedding_status=CASE WHEN EXISTS(SELECT 1 FROM memory_embeddings e
                WHERE e.node_id=memory_nodes.id AND e.user_id=memory_nodes.user_id
                AND e.namespace=memory_nodes.namespace
                AND e.embedding_model=:embedding_model
                AND e.embedding_dimension=:embedding_dimension
                AND e.content_hash={fingerprint})
                THEN 'ready' ELSE 'pending' END
            WHERE {self.visible} AND id=:id AND version=:expected_version AND level>0"""),
            {
                **parameters(self.access),
                "id": node.id,
                "content": node.content,
                "new_version": node.version,
                "updated_at": node.updated_at,
                "expected_version": expected_version,
                "confidence": node.confidence,
                "lifecycle": node.lifecycle_status,
                "fingerprint": node.consolidation_hash,
                "embedding_model": self.embedding_model,
                "embedding_dimension": self.embedding_dimension,
            },
        )
        if result.rowcount != 1:
            raise MemoryConflict("memory version changed")
        self.connection.execute(
            text(f"""UPDATE memory_embeddings SET node_version=:version
            WHERE user_id=:user_id AND namespace=:namespace AND node_id=:id
              AND content_hash={fingerprint}"""),
            {
                **parameters(self.access),
                "id": node.id,
                "version": node.version,
                "content": node.content,
            },
        )

    def search(
        self, query: str, limit: int, filters: SearchFilters | None = None
    ) -> list[MemoryNode]:
        predicate, values = filter_sql(filters, sqlite=self.sqlite)
        substring = (
            "instr(casefold(content),casefold(:query))"
            if self.sqlite
            else "strpos(lower(content),lower(:query))"
        )
        rows = self.connection.execute(
            bind_filters(
                text(f"""SELECT * FROM memory_nodes
            WHERE {self.visible} AND {predicate}
              AND {substring}>0
            ORDER BY updated_at DESC,id LIMIT :limit"""),
                values,
            ),
            {**parameters(self.access), **values, "query": query, "limit": limit},
        ).mappings()
        return [_node(row) for row in rows]

    def pending_profiles(self):
        rows = self.connection.execute(
            text(f"""SELECT * FROM memory_nodes WHERE {self.visible}
            AND lifecycle_status='active' AND NOT is_dirty AND level=3
            AND (last_confirmed_at IS NULL OR last_confirmed_at<updated_at OR needs_review)
            ORDER BY updated_at DESC,id LIMIT 100"""),
            parameters(self.access),
        ).mappings()
        return [_node(row) for row in rows]

    def confirm(self, node_id: UUID) -> None:
        self.connection.execute(
            text(f"""UPDATE memory_nodes SET last_confirmed_at=now(),needs_review=false,
                lifecycle_revision=lifecycle_revision+1
            WHERE {self.visible} AND id=:id"""),
            {**parameters(self.access), "id": node_id},
        )

    def evolve_context(self, node: MemoryNode, context: str) -> MemoryNode:
        row = (
            self.connection.execute(
                text(f"""UPDATE memory_nodes SET context=:context,
            context_revision=context_revision+1,updated_at=now()
            WHERE {self.visible} AND id=:id AND context_revision=:revision AND version=:version
            RETURNING *"""),
                {
                    **parameters(self.access),
                    "id": node.id,
                    "context": context,
                    "revision": node.context_revision,
                    "version": node.version,
                },
            )
            .mappings()
            .first()
        )
        if row is None:
            raise MemoryConflict("context changed concurrently")
        return _node(row)

    def mark_dirty(self, node_ids: tuple[UUID, ...], *, bump: bool = False) -> list[MemoryNode]:
        rows = self.connection.execute(
            text(f"""UPDATE memory_nodes SET is_dirty=true,dirty_revision=dirty_revision+1
            WHERE {self.visible} AND id IN ({self.ids_sql}) AND level>0
              AND lifecycle_status IN ('active','stale','archived') AND (:bump OR NOT is_dirty)
              RETURNING *"""),
            {**parameters(self.access), "ids": list(node_ids), "bump": bump},
        ).mappings()
        return [_node(row) for row in rows]

    def settle_dirty(self, node_id: UUID, *, blocked: bool = False) -> None:
        self.connection.execute(
            text(f"""UPDATE memory_nodes SET is_dirty=false,
            lifecycle_status=CASE WHEN :blocked THEN 'stale' ELSE lifecycle_status END
            WHERE {self.visible} AND id=:id AND level>0"""),
            {**parameters(self.access), "id": node_id, "blocked": blocked},
        )

    def lexical(
        self, query: str, limit: int, filters: SearchFilters, threshold: float
    ) -> list[MemoryNode]:
        args = (self.connection, parameters(self.access), self.visible, query, limit, filters)
        rows = alias_rows(*args)
        rows.extend(lexical_rows(*args, threshold))
        return list({row["id"]: _node(row) for row in rows}.values())[:limit]

    def labelled(self, query, limit, filters):
        predicate, values = filter_sql(filters, sqlite=self.sqlite)
        if self.sqlite:
            domain = "normalize_label(domain)"
            topics = """SELECT n.id,normalize_label(t.value) AS label FROM visible n
                JOIN json_each(n.attributes,'$.topics') t
                WHERE json_type(n.attributes,'$.topics')='array' AND t.type='text'"""
            contains = "instr(:query,label)>0"
        else:
            domain = "lower(normalize(btrim(domain),NFKC))"
            topics = """SELECT n.id,lower(normalize(btrim(t.value),NFKC)) AS label FROM visible n
                CROSS JOIN LATERAL jsonb_array_elements_text(CASE
                WHEN jsonb_typeof(n.attributes->'topics')='array' THEN n.attributes->'topics'
                ELSE '[]'::jsonb END) AS t(value)"""
            contains = "strpos(:query,label)>0"
        statement = text(f"""WITH visible AS (
            SELECT id,domain,attributes FROM memory_nodes
            WHERE {self.visible} AND {predicate} AND level=0),
        topics AS ({topics}),
        labels AS (SELECT id,2 AS tier,{domain} AS label FROM visible
            UNION SELECT id,1 AS tier,label FROM topics)
        SELECT l.tier,l.label,n.* FROM labels l JOIN memory_nodes n ON n.id=l.id
        WHERE length(label) BETWEEN 2 AND 100 AND (tier<>2 OR label<>'general') AND {contains}
        ORDER BY tier DESC,length(label) DESC,label,n.updated_at DESC,n.id LIMIT :limit""")
        rows = self.connection.execute(
            bind_filters(statement, values),
            {**parameters(self.access), **values, "query": normalize(query), "limit": limit},
        ).mappings()
        result = []
        for row in rows:
            data = dict(row)
            tier, label = data.pop("tier"), data.pop("label")
            result.append((tier, label, _node(data)))
        return result

    def eligible(self, node_ids: tuple[UUID, ...], filters: SearchFilters) -> list[MemoryNode]:
        predicate, values = filter_sql(filters, sqlite=self.sqlite)
        statement = text(
            f"SELECT * FROM memory_nodes WHERE {self.visible} AND {predicate} "
            f"AND id IN ({self.ids_sql})"
        )
        rows = self.connection.execute(
            bind_filters(statement, values),
            {**parameters(self.access), **values, "ids": list(node_ids)},
        ).mappings()
        return [_node(row) for row in rows]

    def embedding_failed(self, node_id: UUID, version: int) -> bool:
        return (
            self.connection.execute(
                text(f"""UPDATE memory_nodes SET embedding_status='failed'
            WHERE {self.visible} AND id=:id AND version=:version
                AND lifecycle_status='active' AND embedding_status='pending'"""),
                {**parameters(self.access), "id": node_id, "version": version},
            ).rowcount
            == 1
        )

    def invalidate(self, node_ids: tuple[UUID, ...]) -> None:
        values = {**parameters(self.access), "ids": list(node_ids)}
        self.connection.execute(
            text(f"""UPDATE memory_nodes SET lifecycle_status=CASE WHEN lifecycle_status='archived'
                THEN 'archived' ELSE 'stale' END,
                archived_status=CASE WHEN lifecycle_status='archived' THEN 'stale'
            ELSE archived_status END,
                lifecycle_revision=lifecycle_revision+1
            WHERE user_id=:user_id AND namespace=:namespace AND id IN ({self.ids_sql})
              AND (lifecycle_status='active' OR archived_status='active')"""),
            values,
        )
        self.connection.execute(
            text(f"""UPDATE outbox_events SET status='failed',
            last_error='source invalidated',locked_by=NULL,locked_until=NULL,lease_token=NULL
            WHERE user_id=:user_id AND namespace=:namespace
              AND node_id IN ({self.ids_sql}) AND status IN ('pending','running')"""),
            values,
        )

    def clear_hidden_context_dependents(self, node_ids: tuple[UUID, ...]) -> tuple[UUID, ...]:
        # A shared source can appear in another agent's private annotation. Deletion may
        # remove that dependent copy, but must never read or expose the private body.
        return tuple(
            self.connection.execute(
                text(f"""UPDATE memory_nodes SET context='',context_revision=context_revision+1,
                updated_at=now(),is_dirty=CASE WHEN level>0 THEN true ELSE is_dirty END,
                dirty_revision=dirty_revision+CASE WHEN level>0 THEN 1 ELSE 0 END
            WHERE user_id=:user_id AND namespace=:namespace AND NOT ({self.visible})
              AND context<>'' AND id IN (
                WITH edges AS (
                    SELECT source_id,target_id FROM memory_semantic_edges
                    WHERE user_id=:user_id AND namespace=:namespace
                      AND created_by_event IS NOT NULL
                      AND (source_id IN ({self.ids_sql}) OR target_id IN ({self.ids_sql})))
                SELECT source_id FROM edges UNION SELECT target_id FROM edges)
            RETURNING id"""),
                {**parameters(self.access), "ids": list(node_ids)},
            ).scalars()
        )

    def forget(self, node_ids: tuple[UUID, ...]) -> None:
        values = {**parameters(self.access), "ids": list(node_ids)}
        if not self.sqlite:
            self.connection.execute(
                text(f"""SELECT id FROM memory_nodes WHERE user_id=:user_id
                AND namespace=:namespace AND id IN ({self.ids_sql}) ORDER BY id FOR UPDATE"""),
                values,
            )
        # Engine selects the correction family and derived descendants. No content copies remain.
        statements = [
            f"DELETE FROM memory_version_sources WHERE node_id IN ({self.ids_sql}) "
            f"OR source_id IN ({self.ids_sql})",
            f"DELETE FROM memory_versions WHERE node_id IN ({self.ids_sql})",
            f"DELETE FROM memory_hierarchy_edges WHERE child_id IN ({self.ids_sql}) "
            f"OR parent_id IN ({self.ids_sql})",
            f"DELETE FROM memory_semantic_edges WHERE source_id IN ({self.ids_sql}) "
            f"OR target_id IN ({self.ids_sql})",
            f"DELETE FROM memory_embeddings WHERE node_id IN ({self.ids_sql})",
            f"DELETE FROM outbox_events WHERE node_id IN ({self.ids_sql})",
            f"DELETE FROM memory_audit_events WHERE memory_id IN ({self.ids_sql})",
            f"DELETE FROM memory_nodes WHERE id IN ({self.ids_sql})",
        ]
        for sql in statements:
            # Parenthesize OR predicates before appending the tenant boundary.
            table, predicate = sql.split(" WHERE ", 1)
            self.connection.execute(
                text(
                    table
                    + " WHERE ("
                    + predicate
                    + ") AND user_id=:user_id AND namespace=:namespace"
                ),
                values,
            )


class GraphRepository:
    def __init__(self, connection: Connection, access: AccessContext, nodes: NodeRepository):
        self.connection, self.access, self.nodes = connection, access, nodes
        self.sqlite = connection.dialect.name == "sqlite"
        self.visible = nodes.visible

    def lock_scope(self) -> None:
        if self.sqlite:
            # BEGIN IMMEDIATE already reserves the only SQLite writer.
            return
        # All graph mutations use this short transaction-scoped lock before node/job locks.
        # Structured encoding avoids ambiguity between user and namespace components.
        import json

        self.connection.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": json.dumps([self.access.user_id, self.access.namespace])},
        )

    def neighbors(self, frontier: tuple[UUID, ...], filters: SearchFilters):
        predicate, values = filter_sql(filters, sqlite=self.sqlite)
        # Only symmetric relations can be followed backwards. Apply the same
        # visibility and filter predicates to both endpoints before the per-source cap.
        statement = text(f"""WITH visible AS (
            SELECT * FROM memory_nodes WHERE {self.visible} AND {predicate} AND level=0),
        links AS (
            SELECT source_id AS src,target_id AS dst,relation_type,confidence
            FROM memory_semantic_edges WHERE user_id=:user_id AND namespace=:namespace
                AND source_id IN ({self.nodes.ids_sql})
                AND relation_type IN ('semantic','related_event','same_entity','causal','temporal')
            UNION ALL
            SELECT target_id,source_id,relation_type,confidence
            FROM memory_semantic_edges WHERE user_id=:user_id AND namespace=:namespace
                AND target_id IN ({self.nodes.ids_sql})
                AND relation_type IN ('semantic','related_event','same_entity')),
        weighted AS (
            SELECT src,dst,relation_type,COALESCE(links.confidence,1.0) *
                CASE relation_type WHEN 'same_entity' THEN 0.25 WHEN 'semantic' THEN 0.5
                ELSE 1.0 END AS weight FROM links
            JOIN visible s ON src=s.id JOIN visible t ON dst=t.id WHERE src<>dst),
        best AS (
            SELECT *, row_number() OVER(
                PARTITION BY src,dst ORDER BY weight DESC,relation_type) AS choice
            FROM weighted WHERE weight>0),
        ranked AS (
            SELECT *,row_number() OVER(PARTITION BY src ORDER BY weight DESC,dst) AS position
            FROM best WHERE choice=1)
        SELECT r.src,r.relation_type,r.weight,n.* FROM ranked r JOIN memory_nodes n ON n.id=r.dst
        WHERE r.position<=5 ORDER BY r.src,r.position""")
        rows = self.connection.execute(
            bind_filters(statement, values),
            {**parameters(self.access), **values, "ids": list(frontier)},
        ).mappings()
        result = []
        for row in rows:
            data = dict(row)
            src, relation, weight = data.pop("src"), data.pop("relation_type"), data.pop("weight")
            result.append((src, _node(data), relation, float(weight)))
        return result

    def parents(self, node_id: UUID) -> list[MemoryNode]:
        rows = self.connection.execute(
            text(f"""SELECT * FROM memory_nodes WHERE {self.visible}
            AND id IN (SELECT parent_id FROM memory_hierarchy_edges WHERE user_id=:user_id
                AND namespace=:namespace AND child_id=:id) ORDER BY id"""),
            {**parameters(self.access), "id": node_id},
        ).mappings()
        return [_node(row) for row in rows]

    def replace_sources(self, node_id: UUID, source_ids: tuple[UUID, ...]) -> None:
        if self.nodes.get(node_id) is None:
            raise MemoryAccessDenied("hierarchy parent is not visible")
        self.connection.execute(
            text(f"""DELETE FROM memory_hierarchy_edges
            WHERE user_id=:user_id AND namespace=:namespace AND parent_id=:id
              AND relation_type='member_of' AND child_id NOT IN ({self.nodes.ids_sql})"""),
            {**parameters(self.access), "id": node_id, "ids": list(source_ids)},
        )

    def associate(self, relation: SemanticRelation) -> bool:
        self._visible(relation.source_id, relation.target_id)
        result = self.connection.execute(
            text("""INSERT INTO memory_semantic_edges
            (user_id,namespace,source_id,target_id,relation_type,confidence,context_note,created_by_event)
            VALUES (:user_id,:namespace,:source,:target,:relation,:confidence,:note,:event)
            ON CONFLICT DO NOTHING"""),
            {
                **parameters(self.access),
                "source": relation.source_id,
                "target": relation.target_id,
                "relation": relation.relation_type,
                "confidence": relation.confidence,
                "note": relation.context_note,
                "event": relation.created_by_event,
            },
        )
        return result.rowcount == 1

    def relations(
        self, node_id: UUID, *, active_only: bool = False
    ) -> tuple[SemanticRelation, ...]:
        predicate = (
            "AND s.lifecycle_status='active' AND t.lifecycle_status='active' "
            "AND e.created_by_event IS NOT NULL"
            if active_only
            else ""
        )
        rows = self.connection.execute(
            text(f"""WITH visible AS (
            SELECT * FROM memory_nodes WHERE {self.visible})
            SELECT e.source_id,e.target_id,e.relation_type,e.confidence,
                   e.context_note,e.created_by_event
            FROM memory_semantic_edges e JOIN visible s ON e.source_id=s.id
            JOIN visible t ON e.target_id=t.id
            WHERE e.user_id=:user_id AND e.namespace=:namespace
              AND (e.source_id=:id OR e.target_id=:id) {predicate}
            ORDER BY e.source_id,e.target_id,e.relation_type LIMIT 100"""),
            {**parameters(self.access), "id": node_id},
        ).mappings()
        return tuple(SemanticRelation(**row) for row in rows)

    def context_neighbors(self, node_ids: tuple[UUID, ...]) -> tuple[UUID, ...]:
        rows = self.connection.execute(
            text(f"""SELECT source_id,target_id FROM memory_semantic_edges
            WHERE user_id=:user_id AND namespace=:namespace AND created_by_event IS NOT NULL
              AND (source_id IN ({self.nodes.ids_sql}) OR target_id IN ({self.nodes.ids_sql}))"""),
            {**parameters(self.access), "ids": list(node_ids)},
        )
        ids = dict.fromkeys(node_id for row in rows for node_id in row)
        return tuple(node_id for node_id in ids if self.nodes.get(node_id) is not None)

    def _visible(self, first: UUID, second: UUID):
        if self.nodes.get(first) is None or self.nodes.get(second) is None:
            raise MemoryAccessDenied("relation endpoint is not visible")

    def hierarchy(self, child: MemoryNode, parent: MemoryNode) -> bool:
        self._visible(child.id, parent.id)
        result = self.connection.execute(
            text("""INSERT INTO memory_hierarchy_edges
            (user_id,namespace,child_id,parent_id) VALUES (:user_id,:namespace,:child,:parent)
            ON CONFLICT DO NOTHING"""),
            {**parameters(self.access), "child": child.id, "parent": parent.id},
        )
        return result.rowcount == 1

    def semantic(self, source: MemoryNode, target: MemoryNode, relation: str) -> bool:
        self._visible(source.id, target.id)
        result = self.connection.execute(
            text("""INSERT INTO memory_semantic_edges
            (user_id,namespace,source_id,target_id,relation_type)
            VALUES (:user_id,:namespace,:source,:target,:relation) ON CONFLICT DO NOTHING"""),
            {
                **parameters(self.access),
                "source": source.id,
                "target": target.id,
                "relation": relation,
            },
        )
        return result.rowcount == 1

    def correction_family(self, node_id: UUID) -> tuple[UUID, ...]:
        seed = ":id" if self.sqlite else "CAST(:id AS uuid)"
        ids = self.connection.execute(
            text(f"""WITH RECURSIVE links(a,b) AS (
            SELECT source_id,target_id FROM memory_semantic_edges
                WHERE user_id=:user_id AND namespace=:namespace AND relation_type='supersedes'
            UNION SELECT target_id,source_id FROM memory_semantic_edges
                WHERE user_id=:user_id AND namespace=:namespace AND relation_type='supersedes'
        ), family(id) AS (SELECT {seed}
            UNION SELECT links.b FROM links JOIN family ON links.a=family.id)
            SELECT id FROM family"""),
            {**parameters(self.access), "id": node_id},
        ).scalars()
        return tuple(UUID(str(value)) for value in ids) if self.sqlite else tuple(ids)

    def ancestors(self, node_ids: tuple[UUID, ...]) -> tuple[UUID, ...]:
        ids = self.connection.execute(
            text(f"""WITH RECURSIVE links(child,parent) AS (
            SELECT child_id,parent_id FROM memory_hierarchy_edges
                WHERE user_id=:user_id AND namespace=:namespace
            UNION SELECT source_id,node_id FROM memory_version_sources
                WHERE user_id=:user_id AND namespace=:namespace
        ), affected(id) AS ({self.nodes.ids_sql}
            UNION SELECT links.parent FROM links JOIN affected ON links.child=affected.id)
            SELECT id FROM affected"""),
            {**parameters(self.access), "ids": list(node_ids)},
        ).scalars()
        return tuple(UUID(str(value)) for value in ids) if self.sqlite else tuple(ids)


class VersionRepository:
    def __init__(self, connection: Connection, access: AccessContext, nodes: NodeRepository):
        self.connection, self.access, self.nodes = connection, access, nodes
        self.visible = nodes.visible

    def append(self, version: MemoryVersion) -> None:
        target = self.nodes.get(version.node_id)
        if target is None or target.level == 0 or target.version != version.version:
            raise MemoryConflict("version does not match current derived memory")
        self.connection.execute(
            text("""INSERT INTO memory_versions
            (user_id,namespace,node_id,version,content,reason,confidence,conflict_resolution)
            VALUES (:user_id,:namespace,:id,:version,:content,:reason,:confidence,:conflicts)"""),
            {
                **parameters(self.access),
                "id": version.node_id,
                "version": version.version,
                "content": version.content,
                "reason": version.reason,
                "confidence": version.confidence,
                "conflicts": version.conflict_resolution,
            },
        )
        for source_id in dict.fromkeys(version.source_ids):
            source = self.nodes.get(source_id, lock=True)
            if source is None:
                raise MemoryAccessDenied("version source is not visible")
            if dict(version.source_versions).get(source_id, source.version) != source.version:
                raise MemoryConflict("source version changed")
            self.connection.execute(
                text("""INSERT INTO memory_version_sources
                (user_id,namespace,node_id,version,source_id,source_version)
                VALUES (:user_id,:namespace,:id,:version,:source,:source_version)"""),
                {
                    **parameters(self.access),
                    "id": version.node_id,
                    "version": version.version,
                    "source": source_id,
                    "source_version": source.version,
                },
            )

    def get(self, node_id: UUID, version: int) -> MemoryVersion | None:
        if self.nodes.get(node_id) is None:
            return None
        values = {**parameters(self.access), "id": node_id, "version": version}
        row = (
            self.connection.execute(
                text("""SELECT content,reason,confidence,conflict_resolution FROM memory_versions
            WHERE user_id=:user_id AND namespace=:namespace
              AND node_id=:id AND version=:version"""),
                values,
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        sources = tuple(
            self.connection.execute(
                text("""SELECT source_id,source_version FROM memory_version_sources
            WHERE user_id=:user_id AND namespace=:namespace AND node_id=:id AND version=:version
            ORDER BY source_id"""),
                values,
            ).all()
        )
        ids = tuple(source[0] for source in sources)
        if any(self.nodes.get(source_id) is None for source_id in ids):
            raise MemoryAccessDenied("version source is not visible")
        snapshots = tuple((source_id, source_version) for source_id, source_version in sources)
        evidence = self.evidence(node_id, version)
        return MemoryVersion(
            node_id,
            version,
            row["content"],
            ids,
            row["reason"],
            snapshots,
            tuple(node.id for node in evidence),
            row["confidence"],
            row["conflict_resolution"],
        )

    def current_evidence(self, ids, at):
        """Reject the whole conclusion when any path contains a hidden or outdated version."""
        rows = self.connection.execute(
            text(f"""WITH RECURSIVE snapshot(root,id,version) AS (
            SELECT id,id,version FROM memory_nodes WHERE {self.visible}
                AND id IN ({self.nodes.ids_sql}) AND level>0
            UNION SELECT p.root,s.source_id,s.source_version FROM memory_version_sources s
            JOIN snapshot p ON s.node_id=p.id AND s.version=p.version
            WHERE s.user_id=:user_id AND s.namespace=:namespace),
        eligible AS (SELECT id,version FROM memory_nodes WHERE {self.visible}
            AND lifecycle_status='active' AND (level=0 OR NOT is_dirty)
            AND (valid_from IS NULL OR valid_from<=:at)
            AND (valid_until IS NULL OR valid_until>:at)),
        invalid AS (SELECT p.root FROM snapshot p LEFT JOIN eligible v
                    ON v.id=p.id AND v.version=p.version WHERE v.id IS NULL)
        SELECT p.root,n.* FROM snapshot p JOIN memory_nodes n ON p.id=n.id
            WHERE n.level=0 AND p.root NOT IN (SELECT root FROM invalid) ORDER BY n.id"""),
            {**parameters(self.access), "ids": list(ids), "at": at},
        ).mappings()
        result = {}
        for row in rows:
            data = dict(row)
            root = UUID(str(data.pop("root")))
            result.setdefault(root, []).append(_node(data))
        return result

    def evidence(self, node_id: UUID, version: int) -> tuple[MemoryNode, ...]:
        if self.nodes.get(node_id) is None:
            raise MemoryAccessDenied("evidence root is not visible")
        seed = ":id" if self.nodes.sqlite else "CAST(:id AS uuid)"
        rows = self.connection.execute(
            text(f"""WITH RECURSIVE snapshot(id,version) AS (
            SELECT {seed},CAST(:version AS integer)
            UNION SELECT s.source_id,s.source_version FROM memory_version_sources s
            JOIN snapshot p ON s.node_id=p.id AND s.version=p.version
            WHERE s.user_id=:user_id AND s.namespace=:namespace)
            SELECT * FROM memory_nodes WHERE {self.visible} AND level=0
              AND (id,version) IN (SELECT id,version FROM snapshot) ORDER BY id"""),
            {**parameters(self.access), "id": node_id, "version": version},
        ).mappings()
        return tuple(_node(row) for row in rows)
