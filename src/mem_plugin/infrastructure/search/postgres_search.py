"""Parameterized FTS/trigram SQL; no query is allowed to escape its access predicate."""

import re
from datetime import UTC, datetime

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

from mem_plugin.engine.models import SearchFilters
from mem_plugin.infrastructure.search.lexical import normalize, query_terms

KEYWORD = re.compile(r"[^\W_]+(?:[._-][^\W_]+)*")
MAX_KEYWORDS = 8


def filter_sql(
    filters: SearchFilters | None, *, include_dirty_summaries: bool = False, sqlite: bool = False
) -> tuple[str, dict[str, object]]:
    conditions = ["lifecycle_status='active'"]
    if not include_dirty_summaries:
        conditions.append("(level=0 OR NOT is_dirty)")
        conditions.append("(level<>3 OR (last_confirmed_at>=updated_at AND NOT needs_review))")
    if filters is None:
        return " AND ".join(conditions), {}
    conditions.extend(
        (
            "(valid_from IS NULL OR valid_from<=:as_of)",
            "(valid_until IS NULL OR valid_until>:as_of)",
        )
    )
    values: dict[str, object] = {
        "as_of": datetime.now(UTC) if filters.as_of == "now" else filters.as_of
    }
    for key in ("scope", "domain", "level", "memory_type"):
        value = getattr(filters, key)
        if value is not None:
            conditions.append(f"{key}=:{key}_filter")
            values[key + "_filter"] = str(value) if key == "scope" else value
    for key, operator in (("occurred_after", ">="), ("occurred_before", "<=")):
        value = getattr(filters, key)
        if value is not None:
            conditions.append(f"occurred_at{operator}:{key}")
            values[key] = value
    for key in ("attributes", "domain_payload"):
        value = getattr(filters, key)
        if value:
            conditions.append(
                f"json_contains({key},:{key}_filter)" if sqlite else f"{key} @> :{key}_filter"
            )
            values[key + "_filter"] = value
    return " AND ".join(conditions), values


def bind_filters(statement, values):
    for key in ("attributes_filter", "domain_payload_filter"):
        if key in values:
            statement = statement.bindparams(bindparam(key, type_=JSONB))
    return statement


def substring_pattern(query):
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + escaped.lower() + "%"


def lexical_rows(connection, access, visibility, query, limit, filters, threshold):
    if connection.dialect.name == "sqlite":
        predicate, values = filter_sql(filters, sqlite=True)
        words = query_terms(query)
        params = {**access, **values, "limit": limit, "query": query.casefold()}
        if words and connection.scalar(text("SELECT 1 FROM sqlite_schema WHERE name='memory_fts'")):
            # MATCH only receives quoted, normalized tokens, never user-supplied FTS syntax.
            statement = text(f"""SELECT n.* FROM memory_fts
                JOIN (SELECT * FROM memory_nodes WHERE {visibility} AND {predicate}) n
                ON n.id=memory_fts.node_id WHERE memory_fts MATCH :match
                ORDER BY (instr(casefold(n.content),:query)>0) DESC,
                    rank,n.updated_at DESC,n.id LIMIT :limit""")
            rows = (
                connection.execute(
                    bind_filters(statement, values),
                    {**params, "match": " OR ".join(f'"{word}"' for word in words)},
                )
                .mappings()
                .all()
            )
            if rows:
                return rows
        # Single characters, partial identifiers and SQLite builds without FTS5.
        statement = text(f"""WITH matches AS (
            SELECT *,instr(casefold(content),:query)>0 AS exact_match,
                (SELECT count(*) FROM json_each(:keywords)
                 WHERE instr(casefold(content),value)>0) AS keyword_hits
            FROM memory_nodes WHERE {visibility} AND {predicate})
            SELECT * FROM matches WHERE exact_match OR keyword_hits>0
            ORDER BY exact_match DESC,keyword_hits DESC,updated_at DESC,id LIMIT :limit""")
        return [
            {key: value for key, value in row.items() if key not in ("exact_match", "keyword_hits")}
            for row in connection.execute(
                bind_filters(statement, values), {**params, "keywords": words}
            ).mappings()
        ]
    predicate, values = filter_sql(filters)
    # Transaction-local threshold is reset when this short read transaction closes.
    connection.execute(
        text("SELECT set_config('pg_trgm.similarity_threshold',:value,true)"),
        {"value": str(threshold)},
    )
    statement = text(f"""SELECT * FROM memory_nodes
        WHERE {visibility} AND {predicate} AND (
            search_vector @@ websearch_to_tsquery('simple',:query)
            OR lower(content) LIKE :substring ESCAPE '\\'
            OR lower(content) % lower(:query))
        ORDER BY (strpos(lower(content),lower(:query))>0) DESC,
            ts_rank_cd(search_vector,websearch_to_tsquery('simple',:query)) DESC,
            similarity(lower(content),lower(:query)) DESC,updated_at DESC,id
        LIMIT :limit""")
    params = {**access, **values, "limit": limit}
    rows = (
        connection.execute(
            bind_filters(statement, values),
            {**params, "query": query, "substring": substring_pattern(query)},
        )
        .mappings()
        .all()
    )
    if rows:
        return rows
    keywords = _keywords(query.lower())
    if len(keywords) < 2:
        keywords = query_terms(query)
        if not keywords:
            return rows
    # Whole-query FTS requires every term. Recover candidates that mention some
    # of the terms when there is no whole-query match.
    fallback = text(f"""SELECT * FROM memory_nodes
        WHERE {visibility} AND {predicate} AND lower(content) LIKE ANY(CAST(:patterns AS text[]))
        ORDER BY (SELECT count(*) FROM unnest(CAST(:patterns AS text[])) AS terms(pattern)
                  WHERE lower(content) LIKE pattern) DESC, updated_at DESC, id
        LIMIT :limit""")
    return (
        connection.execute(
            bind_filters(fallback, values),
            {**params, "patterns": [substring_pattern(term) for term in keywords]},
        )
        .mappings()
        .all()
    )


def _keywords(query):
    return list(
        dict.fromkeys(
            term for term in KEYWORD.findall(query) if len(term) >= (4 if term.isdecimal() else 2)
        )
    )[:MAX_KEYWORDS]


def alias_rows(connection, access, visibility, query, limit, filters):
    sqlite = connection.dialect.name == "sqlite"
    predicate, values = filter_sql(filters, sqlite=sqlite)
    if sqlite:
        match = """json_type(attributes,'$.aliases')='array' AND EXISTS(
            SELECT 1 FROM json_each(attributes,'$.aliases') a
            WHERE a.type='text' AND normalize_label(a.value)=:label)"""
    else:
        match = """EXISTS(SELECT 1 FROM jsonb_array_elements_text(
            CASE WHEN jsonb_typeof(attributes->'aliases')='array'
            THEN attributes->'aliases' ELSE '[]'::jsonb END) AS a(label)
            WHERE lower(normalize(btrim(a.label),NFKC))=:label)"""
    statement = text(f"""SELECT * FROM memory_nodes WHERE {visibility} AND {predicate}
        AND ({match}) ORDER BY updated_at DESC,id LIMIT :limit""")
    return (
        connection.execute(
            bind_filters(statement, values),
            {**access, **values, "label": normalize(query), "limit": limit},
        )
        .mappings()
        .all()
    )
