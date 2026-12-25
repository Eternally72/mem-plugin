"""Public, synthetic parity cases for the Lepus session engine on both databases."""

import pytest

from mem_plugin.bootstrap.container import create_note_service
from mem_plugin.engine.models import AccessContext, SearchFilters

A = AccessContext("researcher", "alpha")
B = AccessContext("researcher", "beta")
OFFLINE = {"EMBEDDING_ENABLED": "false", "LIFECYCLE_ENABLED": "false"}


def service(url, **options):
    return create_note_service(url, use_models=False, environ={**OFFLINE, **options})


def card(memory, session, text, name="青禾", kind="project", **options):
    return memory.record(
        A,
        text,
        source_ref={"session_id": session, "turn_id": text},
        attributes={"entities": [{"type": kind, "name": name}]},
        **options,
    )


def test_routes_need_current_distinct_sessions_and_unambiguous_grounding(database_url):
    with service(database_url) as memory:
        first = card(memory, "s1", "青禾发布测试版")
        card(memory, "s1", "青禾测试成功")
        card(memory, "s2", "那个项目周六上线")
        assert not memory.recall(A, "青禾").connections
        second = card(memory, "s2", "青禾还没有上线")
        result = memory.recall(A, "青禾项目", limit=2)
        (route,) = result.connections
        assert route.kind == "project" and route.name == "青禾"
        assert {s.session_id for s in route.sources} == {"s1", "s2"}
        assert {(s.id, s.version) for s in route.sources} == {
            (h.node.id, h.node.version) for h in result.hits
        }
        assert not memory.recall(A, "青禾", limit=1).connections
        assert not memory.recall(B, "青禾").hits
        novel = card(memory, "s3", "我看了《青禾》", kind="work")
        assert not memory.recall(A, "青禾").connections
        typed = memory.recall(A, "青禾项目", filters=SearchFilters(level=1))
        assert typed.connections and all(h.node.id != novel.id for h in typed.hits)
        memory.feedback(A, second.id, "correct", "周六的计划已取消")
        assert not memory.recall(A, "青禾项目").connections
        assert memory.get(A, first.id).content == first.content


def test_capture_is_atomic_bound_to_verbatim_turns_and_idempotent(database_url):
    from mem_plugin.engine.errors import InvalidMemoryInput

    turns = [
        {"turn_id": "u1", "user": "我家在杭州。"},
        {"turn_id": "u2", "user": "周六打算坐飞机回去。"},
    ]
    card = {
        "title": "回乡安排",
        "kind": "plan",
        "summary": "已经到达",
        "sources": [1, 2],
        "entities": [{"type": "place", "name": "杭州"}, {"type": "place", "name": "苏州"}],
    }
    with service(database_url) as memory:
        for bad in (
            {"sources": [2, 1]},
            {"sources": [3]},
            {"sources": [True]},
            {"quotes": ["我家在杭州。", "已完成"]},
        ):
            with pytest.raises(InvalidMemoryInput):
                memory.consolidate(A, "first", turns, episodes=[card, card | bad])
        assert not memory.recall(A, "杭州").hits
        (saved,) = memory.consolidate(A, "first", turns, episodes=[card])
        (again,) = memory.consolidate(A, "first", turns, episodes=[card])
        assert again.id == saved.id
        assert memory.recall(A, "回乡安排").hits[0].node.id == saved.id
        assert saved.content == "我家在杭州。\n周六打算坐飞机回去。"
        assert saved.attributes["entities"] == [{"type": "place", "name": "杭州"}]
        assert saved.memory_type == "plan"
        assert [s["turn_id"] for s in saved.source_ref["sources"]] == ["u1", "u2"]
        (other,) = memory.consolidate(
            A,
            "second",
            [{"turn_id": "x", "user": "周六打算去那边。"}],
            episodes=[card | {"sources": [1]}],
        )
        assert other.attributes["entities"] == []
        assert not memory.recall(A, "杭州").connections


def preference(memory, session, text, signal="饮品=红茶"):
    return memory.consolidate(
        A,
        session,
        [{"turn_id": text, "user": text}],
        episodes=[{"title": "饮品选择", "sources": [1], "kind": "preference", "signal": signal}],
    )[0]


def test_profile_from_user_sources_only_with_conflict_and_priority(database_url):
    with service(database_url) as memory:
        first = preference(memory, "s1", "我喜欢红茶。")
        preference(memory, "s1", "我平时喝茶时喜欢红茶。")
        preference(memory, "s2", "我喜欢红茶。")
        preference(memory, "s3", "我今天临时选择红茶。")
        preference(memory, "s4", "同事说我喜欢红茶。")
        assert not memory.profiles(A)
        second = preference(memory, "s5", "我通常选择红茶。")
        (profile,) = memory.recall(A, "我的饮品偏好").profiles
        assert profile.status == "supported"
        assert {s.id for s in profile.sources} >= {second.id}
        assert not memory.profiles(B)
        assert not memory.recall(A, "其他项目的饮品清单").profiles
        assert not memory.recall(A, "我的饮品偏好", user_text="- 饮品：白水").profiles
        assert not memory.recall(A, "我的饮品偏好", limit=1).profiles
        conflict = preference(memory, "s6", "我喜欢牛奶。", "饮品=牛奶")
        assert not memory.recall(A, "我的饮品偏好").profiles
        memory.forget(A, conflict.id)
        assert memory.recall(A, "我的饮品偏好").profiles
        memory.forget(A, second.id)
        assert not memory.profiles(A)
        preference(memory, "s7", "以后我改用绿茶。", "饮品=绿茶")
        assert memory.recall(A, "我的饮品偏好").profiles[0].status == "updated"
        memory.declare(A, "饮品=白水")
        (best,) = memory.recall(A, "我的饮品偏好").profiles
        assert best.status == "declared" and best.signal == "饮品=白水"
        assert memory.get(A, first.id).content == "我喜欢红茶。"


def test_untrusted_proposals_need_local_versioned_review(database_url):
    from mem_plugin.engine.errors import MemoryConflict

    with service(database_url) as memory:

        def add(s, text):
            return memory.record(
                A,
                text,
                memory_type="preference",
                source_ref={"session_id": s, "turn_id": s, "origin": "declared"},
                attributes={"signal": "饮品=红茶", "declared": True},
            )

        first = add("a", "我喜欢红茶。")
        add("b", "我平时喜欢红茶。")
        (pending,) = memory.profiles(A)
        assert pending.status == "inferred"
        assert not memory.recall(A, "我的饮品偏好").profiles
        memory.review_profile(A, pending.id, "confirm")
        assert memory.recall(A, "我的饮品偏好").profiles[0].status == "confirmed"
        add("c", "我平时偏好红茶。")
        assert memory.profiles(A)[0].status == "confirmed"
        memory.feedback(A, first.id, "correct", "同事喜欢红茶。")
        with pytest.raises(MemoryConflict):
            memory.review_profile(A, pending.id, "confirm")
        (current,) = memory.profiles(A)
        assert current.status == "inferred"
        memory.review_profile(A, current.id, "reject")
        preference(memory, "d", "我通常选择红茶。")
        preference(memory, "e", "我一向喜欢红茶。")
        assert memory.profiles(A)[0].status == "rejected"
        assert not memory.recall(A, "我的饮品偏好").profiles


def test_single_model_call_uses_only_authorized_turns_and_no_automatic_resummary(
    database_url, monkeypatch
):
    import io
    import json

    from mem_plugin.bootstrap.container import create_worker
    from mem_plugin.engine.errors import InvalidMemoryInput

    requests = []

    def respond(request, *, timeout):
        assert request.full_url == "https://synthetic.test/v1/chat/completions"
        body = json.loads(request.data)
        assert [msg["role"] for msg in body["messages"]] == ["system", "user"]
        turns = json.loads(body["messages"][1]["content"])
        assert turns == [{"id": 1, "user": "我喜欢红茶。"}]
        requests.append(turns)
        episodes = [{"title": "饮品", "kind": "preference", "signal": "饮品=红茶", "sources": [1]}]
        message = {"content": json.dumps({"episodes": episodes})}
        return io.BytesIO(json.dumps({"choices": [{"message": message}]}).encode())

    monkeypatch.setattr("mem_plugin.infrastructure.models.clients.urlopen", respond)
    env = {
        **OFFLINE,
        "LLM_PROVIDER": "openai_compatible",
        "MEM_PLUGIN_OPENAI_API_KEY": "synthetic",
        "MEM_PLUGIN_OPENAI_BASE_URL": "https://synthetic.test/v1",
        "MEM_PLUGIN_OPENAI_MODEL": "synthetic-model",
        "GRAPH_ENABLED": "true",
        "CONSOLIDATION_ENABLED": "true",
    }
    with create_note_service(database_url, environ=env) as memory:
        preference(memory, "s0", "我平时选择红茶。")
        with pytest.raises(InvalidMemoryInput):
            memory.consolidate(A, "s1", [{"turn_id": "u", "user": "password=synthetic-secret"}])
        memory.consolidate(A, "s1", [{"turn_id": "u", "user": "我喜欢红茶。"}])
        assert memory.recall(A, "我的饮品偏好").profiles[0].status == "supported"
    with create_worker(database_url, environ=env) as worker:
        assert worker.run_once() is None
    assert len(requests) == 1


def test_upgraded_legacy_data_preserves_only_known_evidence_by_default(database_url):
    from mem_plugin.engine.errors import InvalidMemoryInput, MemoryNotFound

    with service(database_url, MEM_PLUGIN_MEMORY_ARCHITECTURE="legacy") as memory:
        original = memory.record(A, "青禾发布", source_ref={"turn_id": "a"})
        summary = memory.derive(A, "派生的总结", 1, (original.id,))
    if database_url.startswith("postgresql"):
        # Only this test's disposable DB. Rebuild the new indexes on a populated
        # revision 0012 to catch both destructive DDL and invented backfills.
        from pathlib import Path

        from alembic import command
        from alembic.config import Config
        from sqlalchemy import create_engine
        from sqlalchemy.engine import make_url

        config = Config()
        config.set_main_option("script_location", str(Path(__file__).parents[2] / "migrations"))
        engine = create_engine(make_url(database_url).set(drivername="postgresql+psycopg"))
        try:
            with engine.connect() as connection:
                config.attributes["connection"] = connection
                command.downgrade(config, "0012")
                command.upgrade(config, "head")
        finally:
            engine.dispose()
    with service(database_url) as memory:
        assert memory.get(A, original.id).content == "青禾发布"
        assert not memory.recall(A, "派生的总结").hits
        assert not memory.recall(A, "青禾").connections
        with pytest.raises(MemoryNotFound):
            memory.get(A, summary.id)
        with pytest.raises(MemoryNotFound):
            memory.archive(A, summary.id)
        with pytest.raises(MemoryNotFound):
            memory.feedback(A, summary.id, "reject")
        assert not memory.forget(A, summary.id)
        with pytest.raises(InvalidMemoryInput):
            memory.derive(A, "派生的总结", 1, (original.id,))
        with pytest.raises(InvalidMemoryInput):
            memory.recall(A, "青禾", filters=SearchFilters(level=3))
    with service(database_url, MEM_PLUGIN_MEMORY_ARCHITECTURE="legacy") as memory:
        assert memory.get(A, summary.id).content == "派生的总结"


def test_session_cli_decisions_and_explicit_import_use_the_personal_file_only(
    tmp_path, monkeypatch, capsys
):
    import io
    import json
    import sys

    from mem_plugin.bootstrap.session import main

    path = tmp_path / "USER.md"
    env = {
        **OFFLINE,
        "MEM_PLUGIN_SQLITE_PATH": str(tmp_path / "notes.sqlite3"),
        "MEM_PLUGIN_USER_PROFILE_PATH": str(path),
        "MEM_PLUGIN_MCP_TOKEN": "synthetic" * 5,
    }
    for session, user in (("one", "我喜欢红茶。"), ("two", "我偏好红茶。")):
        body = {
            "session_id": session,
            "turns": [{"turn_id": "t", "user": user}],
            "episodes": [
                {"kind": "preference", "title": "饮品", "signal": "饮品=红茶", "sources": [1]}
            ],
        }
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(body)))
        main(["capture"], environ=env)
        assert json.loads(capsys.readouterr().out)[0]["version"] == 1
    main(["profiles"], environ=env)
    (profile,) = json.loads(capsys.readouterr().out)
    assert profile["active"] and not path.exists()
    main(["confirm", profile["id"]], environ=env)
    capsys.readouterr()
    path.write_text("- 饮品：白水")
    main(["profiles"], environ=env)
    (profile,) = json.loads(capsys.readouterr().out)
    assert not profile["active"] and profile["status"] == "confirmed"


def test_earlier_view_excludes_later_sessions_and_correction_drops_original_spans(database_url):
    from datetime import UTC, datetime

    with service(database_url) as memory:

        def submit(session, when):
            return memory.consolidate(
                A,
                session,
                [{"user": "青禾项目开会", "turn_id": "t", "stated_at": when}],
                episodes=[
                    {
                        "kind": "event",
                        "title": "青禾发布",
                        "sources": [1],
                        "entities": [{"type": "project", "name": "青禾"}],
                    }
                ],
            )[0]

        early = submit("a", "2025-01-01T12:00:00+08:00")
        late = submit("b", "2025-05-12T12:00:00+08:00")
        result = memory.recall(
            A, "青禾项目", filters=SearchFilters(as_of=datetime(2025, 2, 1, tzinfo=UTC))
        )
        assert not result.connections
        assert [h.node.id for h in result.hits] == [early.id]
        assert memory.recall(A, "青禾项目").connections
        fixed = memory.feedback(A, late.id, "correct", "青禾项目开会延期").replacement
        assert "sources" not in fixed.source_ref
        assert fixed.source_ref["corrects"] == str(late.id)
        assert memory.recall(A, "青禾项目").connections
        memory.forget(A, fixed.id)
        assert not memory.recall(A, "青禾项目").connections


def test_hypotheses_and_scoped_signals_keep_their_original_turn_boundaries(database_url):
    with service(database_url) as memory:
        turns = [
            {"turn_id": "u", "user": "如果明天下雨，\n我会留在杭州。"},
            {"turn_id": "v", "user": "明天出差。"},
        ]
        episode = {
            "title": "行程",
            "kind": "plan",
            "sources": [1, 2],
            "entities": [{"type": "place", "name": "杭州"}],
        }
        (saved,) = memory.consolidate(A, "weather", turns, episodes=[episode])
        assert not saved.attributes["entities"]

        def choose(sid, area, text):
            return memory.consolidate(
                A,
                sid,
                [{"turn_id": "1", "user": text}, {"turn_id": "2", "user": "只在下午。"}],
                episodes=[
                    {
                        "title": "饮品",
                        "kind": "preference",
                        "scope": area,
                        "sources": [1, 2],
                        "signal": "饮品=红茶",
                    }
                ],
            )[0]

        assert choose("s1", "阅读", "我阅读时偏好红茶。").attributes["signal"] == "阅读·饮品=红茶"
        choose("s2", "工作", "我工作时偏好红茶。")
        assert not memory.profiles(A)
        choose("s3", "阅读", "阅读时我喜欢红茶。")
        assert [item.signal for item in memory.profiles(A)] == ["阅读·饮品=红茶"]


def test_one_turn_can_support_several_cards_without_duplicating_on_retry(database_url):
    with service(database_url) as memory:
        turns = [{"turn_id": "t1", "user": "我登记了青禾项目，明天准备出差。"}]
        episodes = [
            {"kind": "event", "title": "项目登记", "sources": [1]},
            {"kind": "plan", "title": "出差计划", "sources": [1]},
        ]
        result = memory.consolidate(A, "s1", turns, episodes=episodes)
        assert len({n.id for n in result}) == 2
        assert memory.consolidate(A, "s1", turns, episodes=episodes) == result


def test_filtering_precedes_profile_budget_and_idempotency_precedes_cleaning(database_url):
    from mem_plugin.engine.errors import MemoryConflict

    with service(database_url) as memory:
        chosen = memory.declare(A, "饮品=茶")
        memory.declare(A, "颜色=蓝色")
        result = memory.recall(
            A, "我的偏好", 1, SearchFilters(level=2, attributes={"signal": "饮品=茶"})
        )
        assert [h.node.id for h in result.hits] == [chosen.id]
        card(memory, "s", "未提到任何项目", name="青禾", idempotency_key="same")
        with pytest.raises(MemoryConflict):
            card(memory, "s", "未提到任何项目", name="白云", idempotency_key="same")


def test_updated_is_bound_to_one_statement_even_with_context(database_url):
    with service(database_url) as memory:
        turns = [
            {"turn_id": "a", "user": "以后我改用绿茶。"},
            {"turn_id": "b", "user": "今天采购。"},
        ]
        (card,) = memory.consolidate(
            A,
            "s1",
            turns,
            episodes=[
                {
                    "kind": "preference",
                    "title": "长期饮品调整",
                    "signal": "饮品=绿茶",
                    "sources": [1, 2],
                }
            ],
        )
        (profile,) = memory.profiles(A)
        assert profile.status == "updated" and profile.sources[0].id == card.id
        memory.record(
            A,
            "我喜欢白水",
            memory_type="preference",
            source_ref={"session_id": "run2"},
            attributes={"signal": "饮品=白水", "signal_updated": True},
        )
        assert [item.signal for item in memory.profiles(A) if item.active] == ["饮品=绿茶"]
