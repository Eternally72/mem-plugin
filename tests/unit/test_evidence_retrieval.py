"""Offline memory regression scenarios. No host, model or persistent database."""

import pytest

from mem_plugin.bootstrap.container import create_note_service
from mem_plugin.engine.models import AccessContext

A = AccessContext("researcher", "alpha")
B = AccessContext("researcher", "beta")


def service(url, **options):
    return create_note_service(
        url,
        use_models=False,
        environ={
            "EMBEDDING_ENABLED": "false",
            "CONSOLIDATION_ENABLED": "false",
            "LIFECYCLE_ENABLED": "false",
            **options,
        },
    )


def test_chinese_recall_and_aliases_without_a_model(database_url):
    with service(database_url) as memory:
        note = memory.record(A, "雾谷的观测窗口在凌晨", attributes={"aliases": ["CI-17"]})
        memory.record(A, "山地活动手册")
        memory.record(B, "雾谷活动日", attributes={"aliases": ["CI-17"]})
        assert [h.node.id for h in memory.recall(A, "雾谷活动日").hits] == [note.id]
        assert memory.recall(A, "ｃｉ-17").hits[0].node.id == note.id
        assert not memory.recall(A, "雾谷活动日", mode="literal").hits
        assert not memory.recall(A, '冰川活动日 " OR *').hits
        memory.forget(A, note.id)
        assert not memory.recall(A, "CI-17").hits


def legacy(url, **options):
    return service(url, MEM_PLUGIN_MEMORY_ARCHITECTURE="legacy", **options)


def test_expansion_is_opt_in_bounded_and_every_step_must_remain_visible(database_url):
    with legacy(database_url, RETRIEVAL_GRAPH_ENABLED="true") as memory:
        seed = memory.record(A, "月湖站", scope="user_global")
        middle = memory.record(A, "蓝门", related_ids=[seed.id])
        end = memory.record(A, "石桥", related_ids=[middle.id], scope="user_global")
        memory.record(A, "山路", related_ids=[end.id])
        other = memory.record(A, "旧门")
        memory.link_semantic(A, seed.id, other.id, "contradicts")
        result = memory.recall(A, "月湖站")
        assert [hit.node.id for hit in result.hits] == [seed.id, middle.id, end.id]
        assert result.hits[2].path == (seed.id, middle.id, end.id)
        assert result.hits[2].channels == ("graph",)
        assert result.hits[2].channel_scores["graph"] > 0
        assert "lifecycle" in result.hits[2].channel_scores
        assert len(memory.recall(B, "月湖站").hits) == 1
        assert len(memory.recall(A, "月湖站", mode="literal").hits) == 1
    with legacy(database_url) as memory:
        assert len(memory.recall(A, "月湖站").hits) == 1
    with legacy(database_url, RETRIEVAL_GRAPH_ENABLED="true") as memory:
        memory.feedback(A, middle.id, "reject")
        assert len(memory.recall(A, "月湖站").hits) == 1


def test_only_independent_facts_support_a_domain_or_topic(database_url):
    with legacy(database_url) as memory:

        def write(text, turn):
            return memory.record(
                A,
                text,
                domain="望远镜",
                attributes={"topics": ["雨夜"]},
                source_ref={"turn_id": turn},
            )

        first = write("使用蓝色滤镜", "s1")
        write("延长曝光", "s1")
        assert not memory.recall(A, "望远镜的设置").hits
        assert not memory.recall(A, "雨夜").hits
        # Matching must be able to reassign a repeated fact to a second turn.
        duplicate = write("使用蓝色滤镜", "s2")
        summary = memory.recall(A, "望远镜的设置")
        assert len(summary.hits) == 2
        assert {h.node.source_ref["turn_id"] for h in summary.hits} == {"s1", "s2"}
        assert summary.group.level == 2 and summary.group.label == "望远镜"
        assert memory.recall(A, "雨夜").group.level == 1
        assert not memory.recall(B, "雨夜").hits
        assert len(memory.recall(A, "蓝色滤镜").hits) == 1
        assert len(memory.recall(A, "蓝色滤镜", mode="literal").hits) == 2
        memory.feedback(A, duplicate.id, "reject")
        assert not memory.recall(A, "雨夜").hits
        assert memory.recall(A, "蓝色滤镜").hits[0].node.id == first.id


def test_profile_confirmation_is_bound_to_a_version_and_current_evidence(database_url):

    from mem_plugin.engine.errors import MemoryConflict

    with legacy(database_url) as memory:
        first = memory.record(A, "第一次选择纸质记录", source_ref={"turn_id": 1})
        second = memory.record(A, "另一次打印了报告", source_ref={"turn_id": 2})
        topic = memory.derive(A, "归档", 1, (first.id, second.id))
        domain = memory.derive(A, "工作资料", 2, (topic.id,))
        profile = memory.derive(A, "偏好纸张", 3, (domain.id,))
        assert not memory.recall(A, "偏好").hits
        memory.feedback(A, profile.id, "confirm", expected_version=1)
        with pytest.raises(MemoryConflict):
            memory.feedback(A, profile.id, "reject", expected_version=1)
        assert memory.recall(A, "偏好").hits[0].node.id == profile.id
        memory.publish(A, profile.id, 1, "偏好纸质报告", (domain.id,), "revise")
        assert not memory.recall(A, "偏好").hits
        with pytest.raises(MemoryConflict):
            memory.feedback(A, profile.id, "confirm", expected_version=1)
        with pytest.raises(MemoryConflict):
            memory.feedback(A, profile.id, "reject", expected_version=1)
        memory.feedback(A, profile.id, "confirm", expected_version=2)
        memory.feedback(A, first.id, "correct", "首次采用的是电子报告")
        assert not memory.recall(A, "偏好").hits


def test_summary_validity_and_current_lifecycle_ranking(database_url):
    from datetime import UTC, datetime, timedelta

    from mem_plugin.engine.models import SearchFilters

    with legacy(database_url) as memory:
        now = datetime.now(UTC)
        old = memory.record(A, "海星旧路线", valid_until=now - timedelta(days=3))
        memory.derive(A, "冰原方案", 1, (old.id,))
        assert not memory.recall(A, "冰原").hits
        assert not memory.search(A, "冰原")
        assert memory.recall(A, "冰原", filters=SearchFilters(as_of=now - timedelta(days=4))).hits
        preferred = memory.record(A, "观测采用红灯", memory_type="constraint")
        memory.record(A, "观测采用黄灯", memory_type="event")
        hits = memory.recall(A, "观测").hits
        assert hits[0].node.id == preferred.id
        assert hits[0].channel_scores["lifecycle"] > 1
        assert (
            "lifecycle"
            not in memory.recall(A, "观测", filters=SearchFilters(as_of=now)).hits[0].channel_scores
        )


def test_local_review_rejects_stale_ids_and_mcp_cannot_self_approve(database_url, capsys):
    import json

    from mem_plugin.bootstrap.profile_review import main
    from mem_plugin.engine.errors import MemoryAccessDenied, MemoryConflict

    env = {
        "DATABASE_URL": database_url,
        "MEM_PLUGIN_MEMORY_ARCHITECTURE": "legacy",
        "EMBEDDING_ENABLED": "false",
        "MEM_PLUGIN_MCP_TOKEN": "synthetic" * 5,
        "MEM_PLUGIN_USER_ID": A.user_id,
        "MEM_PLUGIN_AGENT_ID": A.agent_id,
    }
    if database_url.startswith("sqlite:///"):
        env["MEM_PLUGIN_DB_BACKEND"] = "sqlite"
        env["MEM_PLUGIN_SQLITE_PATH"] = database_url.removeprefix("sqlite:///")
    with legacy(database_url) as memory:
        notes = [
            memory.record(A, text, source_ref={"turn_id": "same"})
            for text in ["画了折线图", "增加图例"]
        ]
        topic = memory.derive(A, "图表", 1, tuple(n.id for n in notes))
        domain = memory.derive(A, "画图", 2, (topic.id,))
        profile = memory.derive(A, "偏爱可视化", 3, (domain.id,))
        with pytest.raises(MemoryAccessDenied):
            memory.feedback(A, profile.id, "confirm")
        with pytest.raises(MemoryConflict):
            memory.feedback(A, profile.id, "confirm", expected_version=1)
    main(["list"], environ=env)
    assert json.loads(capsys.readouterr().out)["id"] == str(profile.id)
    main(["reject", str(profile.id), "1"], environ=env)
    with legacy(database_url) as memory:
        assert not memory.pending_profiles(A)
        assert not memory.recall(A, "可视化").hits


@pytest.mark.parametrize("version", [2, 3])
def test_upgrading_existing_sqlite_rebuilds_index_and_keeps_note_ids(tmp_path, version):
    import sqlite3
    from pathlib import Path

    schema = Path(__file__).parents[2] / "src/mem_plugin/infrastructure/persistence/sqlite"
    path = tmp_path / "legacy.db"
    path.touch(mode=0o600)
    old_id = "11111111-1111-1111-1111-111111111111"
    with sqlite3.connect(path) as db:
        db.executescript((schema / "schema.sql").read_text())
        db.executescript((schema / "embedding_schema.sql").read_text())
        db.execute("PRAGMA application_id=0x4D454D31")
        db.execute(f"PRAGMA user_version={version}")
        db.execute(
            """INSERT INTO memory_nodes
            (id,user_id,namespace,agent_id,scope,node_kind,level,memory_type,domain,
            content,created_at,updated_at)
            VALUES (?,?,?,?,'agent_private','atomic',0,'event','general',
                '青栗实验室记录','2025-01-02T00:00:00+00:00','2025-01-02T00:00:00+00:00')""",
            (old_id, A.user_id, A.namespace, A.agent_id),
        )
    db.close()
    with service(f"sqlite:///{path}") as memory:
        assert str(memory.recall(A, "青栗的地点").hits[0].node.id) == old_id
        with sqlite3.connect(path) as inspection:
            if inspection.execute("SELECT 1 FROM pragma_module_list WHERE name='fts5'").fetchone():
                assert inspection.execute(
                    "SELECT node_id FROM memory_fts WHERE memory_fts MATCH '青栗'"
                ).fetchone() == (old_id,)
        inspection.close()
        assert memory.forget(A, old_id)
    with service(f"sqlite:///{path}") as memory:
        assert not memory.recall(A, "青栗").hits


def test_review_protects_direct_access_and_no_new_evidence_from_correction(database_url):

    from mem_plugin.engine.errors import MemoryAccessDenied, MemoryConflict

    with legacy(database_url) as memory:
        first = memory.record(
            A,
            "东站的记录",
            domain="路线",
            attributes={"aliases": ["hub-01"]},
            source_ref={"turn_id": 1},
        )
        second = memory.record(A, "等候换乘", domain="路线", source_ref={"turn_id": 1})
        memory.record(A, "买票", domain="路线")
        replacement = memory.feedback(A, first.id, "correct", "西站的记录").replacement
        assert not memory.recall(A, "路线").hits
        assert memory.recall(A, "hub-01").hits[0].node.id == replacement.id
        topic = memory.derive(A, "通勤", 1, (second.id, replacement.id))
        pattern = memory.derive(A, "交通", 2, (topic.id,))
        profile = memory.derive(A, "经常坐车", 3, (pattern.id,))
        with pytest.raises(MemoryAccessDenied):
            memory.get(A, profile.id)
        with pytest.raises(MemoryConflict):
            memory.feedback(A, profile.id, "confirm", expected_version=1)
