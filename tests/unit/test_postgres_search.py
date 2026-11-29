from unittest.mock import Mock

from mem_plugin.infrastructure.search.postgres_search import lexical_rows


def test_long_query_with_no_whole_match_tries_individual_keywords_in_same_scope():
    connection = Mock()
    fallback = [{"id": "matching-note"}]
    result = Mock()
    result.mappings.return_value.all.side_effect = [[], fallback]
    connection.execute.return_value = result

    rows = lexical_rows(
        connection,
        {"namespace": "current"},
        "namespace=:namespace",
        "正式段 回撤 收益 skipped_signals 920493.BJ",
        5,
        None,
        0.2,
    )

    assert rows == fallback
    statement, params = connection.execute.call_args.args
    assert "namespace=:namespace" in str(statement)
    assert "lifecycle_status='active'" in str(statement)
    assert params["namespace"] == "current" and params["limit"] == 5
    assert params["patterns"] == [
        "%正式段%",
        "%回撤%",
        "%收益%",
        r"%skipped\_signals%",
        "%920493.bj%",
    ]
