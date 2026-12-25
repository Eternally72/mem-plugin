"""Version-bound side indexes shared by SQLite and PostgreSQL."""

from sqlalchemy import text

from mem_plugin.engine.errors import MemoryAccessDenied
from mem_plugin.infrastructure.persistence.postgres.repositories import _node, parameters
from mem_plugin.infrastructure.search.postgres_search import bind_filters, filter_sql


class CardRepository:
    def __init__(self, connection, access, nodes):
        self.db, self.nodes = connection, nodes
        self.params = parameters(access)

    def add(self, node, session, tags, signal, origin):
        if node.level or any(
            getattr(node, k) != self.params[k] for k in ("user_id", "namespace", "agent_id")
        ):
            raise MemoryAccessDenied("invalid card owner")
        self.db.execute(
            text("""INSERT INTO memory_session_cards(node_id,version,session_id,signal,origin)
                VALUES(:id,:version,:session,:signal,:origin)"""),
            dict(id=node.id, version=node.version, session=session, signal=signal, origin=origin),
        )
        if tags:
            self.db.execute(
                text("""INSERT INTO memory_card_entities(node_id,kind,name)
                    VALUES(:id,:kind,:name)"""),
                [dict(id=node.id, kind=kind, name=name) for kind, name in tags],
            )

    def _rows(self, sql, filters, **params):
        predicate, values = filter_sql(filters, sqlite=self.nodes.sqlite)
        statement = text(f"""WITH visible AS (
            SELECT * FROM memory_nodes WHERE {self.nodes.visible} AND {predicate} AND level=0
            AND COALESCE(valid_from,created_at)<=:as_of
        ) {sql}""")
        return self.db.execute(bind_filters(statement, values), {**self.params, **values, **params})

    def names(self, query, filters):
        match = "instr(:query,e.name)" if self.nodes.sqlite else "strpos(:query,e.name)"
        return self._rows(
            f"""SELECT DISTINCT e.kind,e.name FROM visible n
            JOIN memory_session_cards c ON c.node_id=n.id AND c.version=n.version
            JOIN memory_card_entities e ON e.node_id=c.node_id
            WHERE {match}>0 LIMIT 17""",
            filters,
            query=query,
        ).all()

    def members(self, kind, name, filters):
        rows = self._rows(
            """SELECT n.* FROM visible n
            JOIN memory_session_cards c ON c.node_id=n.id AND c.version=n.version
            JOIN memory_card_entities e ON e.node_id=c.node_id
            WHERE e.kind=:kind AND e.name=:name
            ORDER BY COALESCE(n.valid_from,n.created_at) DESC,n.created_at DESC,n.id LIMIT 64""",
            filters,
            kind=kind,
            name=name,
        )
        return [_node(row) for row in rows.mappings()]

    def signals(self, filters):
        rows = self._rows(
            """SELECT n.*,c.origin,c.signal FROM visible n
            JOIN memory_session_cards c ON c.node_id=n.id AND c.version=n.version
            WHERE n.scope='agent_private' AND n.agent_id=:agent_id AND c.signal<>''
            ORDER BY COALESCE(n.valid_from,n.created_at) DESC,n.created_at DESC,n.id""",
            filters,
        )
        for row in rows.mappings():
            values = dict(row)
            origin, signal = values.pop("origin"), values.pop("signal")
            yield _node(values), origin, signal

    def decisions(self):
        return {
            claim: (status, evidence)
            for claim, status, evidence in self.db.execute(
                text("""SELECT claim,status,evidence FROM memory_profile_reviews
                WHERE user_id=:user_id AND namespace=:namespace AND agent_id=:agent_id"""),
                self.params,
            )
        }

    def review(self, claim, status, evidence):
        self.db.execute(
            text("""INSERT INTO memory_profile_reviews(
                user_id,namespace,agent_id,claim,status,evidence)
            VALUES(:user_id,:namespace,:agent_id,:claim,:status,:evidence)
            ON CONFLICT(user_id,namespace,agent_id,claim) DO UPDATE SET
            status=excluded.status,evidence=excluded.evidence"""),
            {**self.params, "claim": claim, "status": status, "evidence": evidence},
        )

    def clear_reviews(self):
        self.db.execute(
            text("""DELETE FROM memory_profile_reviews
            WHERE user_id=:user_id AND namespace=:namespace AND agent_id=:agent_id"""),
            self.params,
        )
