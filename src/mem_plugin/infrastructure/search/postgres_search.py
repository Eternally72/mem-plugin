"""Parameterized FTS/trigram SQL; no query is allowed to escape its access predicate."""

import re

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

from mem_plugin.engine.models import SearchFilters

KEYWORD = re.compile(r"[^\W_]+(?:[._-][^\W_]+)*")
MAX_KEYWORDS = 8


def filter_sql(
    filters: SearchFilters | None, *, include_dirty_summaries: bool = False, sqlite: bool = False
) -> tuple[str, dict[str, object]]:
    conditions = ["lifecycle_status='active'"]
    if not include_dirty_summaries:
        conditions.append("(level=0 OR NOT is_dirty)")
    if filters is None:
        return " AND ".join(conditions), {}
    conditions.extend(
        (
            "(valid_from IS NULL OR valid_from<=:as_of)",
            "(valid_until IS NULL OR valid_until>:as_of)",
        )
    )
    values: dict[str, object] = {"as_of": filters.as_of}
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
        terms = _keywords(query)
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
                bind_filters(statement, values),
                {**access, **values, "limit": limit, "query": query.casefold(), "keywords": terms},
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
