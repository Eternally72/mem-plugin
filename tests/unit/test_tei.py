import asyncio
import io
import json

import pytest
from httpx2 import ASGITransport, AsyncClient

from mem_plugin.bootstrap.container import create_note_service, create_worker
from mem_plugin.engine.models import AccessContext
from mem_plugin.interfaces.http.app import create_app
from mem_plugin.interfaces.mcp.context import ToolIdentity

ACCESS = AccessContext("synthetic-user", "synthetic-agent")
EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
RERANK_MODEL = "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1"
QUERY = "紫色抽屉"
NOTES = [f"测试饼干配方 {index}" for index in range(10)]


@pytest.fixture
def tei(monkeypatch):
    calls = []

    def http(request, *, timeout):
        assert request.method == "POST"
        body = json.loads(request.data)
        calls.append((request.full_url, body))
        if request.full_url == "http://127.0.0.1:18081/v1/embeddings":
            assert request.get_header("Authorization") is None
            assert body["model"] == EMBEDDING_MODEL
            assert "dimensions" not in body
            [content] = body["input"]
            if content == "错误维度":
                vector = [1.0] * 511
            elif content == "非有限数值":
                vector = [float("inf")] + [0.0] * 511
            else:
                index = NOTES.index(content) if content in NOTES else 0
                vector = [1.0, index / 10] + [0.0] * 510
            model = "synthetic-other-512-model" if content == "错误模型" else EMBEDDING_MODEL
            answer = {"model": model, "data": [{"embedding": vector}]}
        elif request.full_url == "https://legacy.example.test/v1/embeddings":
            assert body["model"] == "qwen3.7-text-embedding-flash"
            assert body["dimensions"] == 1024
            answer = {"data": [{"embedding": [1.0] + [0.0] * 1023}]}
        else:
            assert request.full_url == "http://127.0.0.1:18082/rerank"
            assert request.get_header("Authorization") == "Bearer local-test-token"
            assert body["query"] == QUERY
            assert set(body) == {"query", "texts"}
            answer = [
                {"index": 0, "score": 0.2},
                {"index": len(body["texts"]) - 1, "score": 0.9},
            ]
        return io.BytesIO(json.dumps(answer).encode())

    monkeypatch.setattr("mem_plugin.infrastructure.models.clients.urlopen", http)
    return calls


def settings(**overrides):
    return {
        "EMBEDDING_PROVIDER": "tei",
        "RERANK_PROVIDER": "tei",
        "RETRIEVAL_RERANK_ENABLED": "true",
        "TEI_RERANK_API_KEY": "local-test-token",
        "CONSOLIDATION_ENABLED": "false",
        "GRAPH_ENABLED": "false",
        "LIFECYCLE_ENABLED": "false",
        **overrides,
    }


async def mcp(client, name, **arguments):
    response = await client.post(
        "/mcp",
        headers={
            "Authorization": "Bearer synthetic-mcp-token",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response.status_code == 200, response.text
    if response.headers["content-type"].startswith("text/event-stream"):
        event = next(line[6:] for line in response.text.splitlines() if line.startswith("data: "))
        body = json.loads(event)
    else:
        body = response.json()
    result = body["result"]
    assert not result.get("isError"), result
    return result["structuredContent"]


def run_mcp(database_url, env, scenario):
    async def run():
        with create_note_service(database_url, environ=env) as memory:
            app = create_app(
                memory,
                identity=ToolIdentity(ACCESS, frozenset({ACCESS.namespace})),
                mcp_url="http://synthetic.test/mcp",
                token="synthetic-mcp-token",
                resolve_scoped={}.get,
            )
            async with (
                app.router.lifespan_context(app),
                AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://synthetic.test"
                ) as client,
            ):
                await scenario(client)

    asyncio.run(asyncio.wait_for(run(), timeout=20))


@pytest.mark.parametrize("maximum", [8, 3])
def test_tei_worker_and_search_map_rerank_scores(database_url, tei, maximum):
    env = settings()
    if maximum != 8:
        env["RETRIEVAL_RERANK_MAX_CANDIDATES"] = str(maximum)

    async def scenario(client):
        for note in NOTES:
            result = await mcp(client, "memory.record", content=note)
            assert result["embedding_status"] == "pending"
        with create_worker(database_url, environ=env, task_group="embedding") as worker:
            assert [worker.run_once() for _ in NOTES] == ["completed"] * len(NOTES)
            assert worker.run_once() is None
        result = await mcp(client, "memory.search", query=QUERY, limit=10)
        hits = result["memories"]
        assert result["mode"] == "hybrid" and result["degraded_reasons"] == []
        assert tei[-1][1]["texts"] == NOTES[:maximum]
        assert [hit["content"] for hit in hits[:2]] == [NOTES[maximum - 1], NOTES[0]]
        assert [hit["channel_scores"]["rerank"] for hit in hits[:2]] == [0.9, 0.2]
        assert len(hits) == len(NOTES) and all("vector" in hit["channels"] for hit in hits)
        assert all("rerank" not in hit["channel_scores"] for hit in hits[2:])

    run_mcp(database_url, env, scenario)


@pytest.mark.parametrize("content", ["错误维度", "非有限数值", "错误模型"])
def test_tei_invalid_document_and_query_vectors_are_rejected(database_url, tei, content):
    env = settings(RETRIEVAL_RERANK_ENABLED="false")

    async def scenario(client):
        note = await mcp(client, "memory.record", content=content)
        with create_worker(database_url, environ=env, task_group="embedding") as worker:
            assert worker.run_once() == "failed"
            assert worker.run_once() is None
        result = await mcp(client, "memory.get", memory_id=note["id"])
        assert result["embedding_status"] == "failed"
        result = await mcp(client, "memory.search", query=content)
        assert result["mode"] == "keyword"
        assert result["degraded_reasons"] == ["embedding_unavailable"]
        assert [hit["id"] for hit in result["memories"]] == [note["id"]]
        assert "vector" not in result["memories"][0]["channels"]

    run_mcp(database_url, env, scenario)


def test_reembed_old_note_without_mixing_vector_spaces(database_url, tei, capsys):
    from mem_plugin.bootstrap.reembed import main

    env = settings(RETRIEVAL_RERANK_ENABLED="false", DATABASE_URL=database_url)
    if database_url.startswith("sqlite:///"):
        env["MEM_PLUGIN_DB_BACKEND"] = "sqlite"
        env["MEM_PLUGIN_SQLITE_PATH"] = database_url.removeprefix("sqlite:///")
    legacy = settings(
        EMBEDDING_PROVIDER="bailian",
        EMBEDDING_BASE_URL="https://legacy.example.test/v1",
        EMBEDDING_API_KEY="legacy-synthetic",
        RETRIEVAL_RERANK_ENABLED="false",
    )
    with create_note_service(database_url, environ=legacy) as memory:
        old = memory.record(ACCESS, NOTES[0])
    with create_worker(database_url, environ=legacy, task_group="embedding") as worker:
        assert worker.run_once() == "completed"

    async def scenario(client):
        assert (await mcp(client, "memory.search", query=QUERY))["memories"] == []
        for expected in [1, 0]:
            main(["--namespace", ACCESS.namespace], environ=env)
            assert json.loads(capsys.readouterr().out)["queued"] == expected
        with create_worker(database_url, environ=env, task_group="embedding") as worker:
            assert worker.run_once() == "completed"
            assert worker.run_once() is None
        main(["--namespace", ACCESS.namespace], environ=env)
        assert json.loads(capsys.readouterr().out)["queued"] == 0
        result = await mcp(client, "memory.search", query=QUERY)
        assert [hit["id"] for hit in result["memories"]] == [str(old.id)]
        assert result["memories"][0]["channels"] == ["vector"]

    run_mcp(database_url, env, scenario)
    with create_note_service(database_url, environ=legacy) as memory:
        assert [hit.node.id for hit in memory.recall(ACCESS, QUERY).hits] == [old.id]


def test_mcp_returns_paths_and_scoped_group_without_models(database_url):
    async def scenario(client):
        first = await mcp(
            client, "memory.record", content="水星河口", domain="地貌", source_ref={"turn_id": 1}
        )
        second = await mcp(
            client,
            "memory.record",
            content="北方海岸",
            domain="地貌",
            source_ref={"turn_id": 2},
            related_ids=[first["id"]],
        )
        result = await mcp(client, "memory.search", query="水星", mode="keyword")
        ids = [first["id"], second["id"]]
        assert [n["id"] for n in result["memories"]] == ids
        assert result["memories"][1]["path"] == ids
        assert result["memories"][1]["path_relations"] == ["related_event"]
        group = (await mcp(client, "memory.search", query="地貌", mode="keyword"))["group"]
        assert group["level"] == 2 and set(group["source_ids"]) == set(ids)

    run_mcp(
        database_url,
        settings(
            EMBEDDING_ENABLED="false",
            RETRIEVAL_RERANK_ENABLED="false",
            RETRIEVAL_GRAPH_ENABLED="true",
            MEM_PLUGIN_MEMORY_ARCHITECTURE="legacy",
        ),
        scenario,
    )


def test_rerank_withdrawal_cannot_reveal_a_broken_path(database_url, monkeypatch):
    env = settings(
        EMBEDDING_ENABLED="false",
        RETRIEVAL_GRAPH_ENABLED="true",
        MEM_PLUGIN_MEMORY_ARCHITECTURE="legacy",
    )
    with create_note_service(database_url, environ=env) as memory:
        source = memory.record(ACCESS, "山顶信标")
        middle = memory.record(ACCESS, "山腰车站", related_ids=[source.id])
        target = memory.record(ACCESS, "谷底村庄", related_ids=[middle.id])

        def rerank(request, *, timeout):
            assert request.full_url == "http://127.0.0.1:18082/rerank"
            texts = json.loads(request.data)["texts"]
            memory.feedback(ACCESS, middle.id, "reject")
            return io.BytesIO(
                json.dumps([{"index": texts.index(target.content), "score": 0.99}]).encode()
            )

        monkeypatch.setattr("mem_plugin.infrastructure.models.clients.urlopen", rerank)
        result = memory.recall(ACCESS, "信标", mode="keyword")
        assert [hit.node.id for hit in result.hits] == [source.id]
        assert not result.degraded_reasons


def test_mcp_session_cards_use_versioned_links_and_ignore_forged_approvals(database_url):
    async def scenario(client):
        ids = []
        for i, text in enumerate(("青禾计划试运行", "青禾已进入测试")):
            note = await mcp(
                client,
                "memory.record",
                content=text,
                session_id=f"s{i}",
                turn_id="t1",
                attributes={"entities": [{"type": "project", "name": "青禾"}]},
            )
            ids.append(note["id"])
            await mcp(
                client,
                "memory.record",
                memory_type="preference",
                session_id=f"s{i}",
                content=["我喜欢红茶。", "我更喜欢红茶。"][i],
                turn_id="t2",
                attributes={"signal": "饮品=红茶", "declared": True},
                source_ref={"origin": "user"},
            )
        results = await mcp(client, "memory.search", query="青禾项目")
        (link,) = results["connections"]
        assert link["level"] == 1 and {s["id"] for s in link["sources"]} == set(ids)
        assert not (await mcp(client, "memory.search", query="我的饮品偏好", level=2))["profiles"]
        await mcp(client, "memory.forget", memory_id=ids[0])
        assert not (await mcp(client, "memory.search", query="青禾项目"))["connections"]

    run_mcp(database_url, {"EMBEDDING_ENABLED": "false"}, scenario)


def test_session_reranker_cannot_reintroduce_withdrawn_sources(database_url, monkeypatch):
    env = settings(EMBEDDING_ENABLED="false")
    with create_note_service(database_url, environ=env) as memory:
        first, second = [
            memory.record(
                ACCESS,
                f"青禾记录 {i}",
                source_ref={"session_id": f"s{i}"},
                attributes={"entities": [{"type": "project", "name": "青禾"}]},
            )
            for i in range(2)
        ]

        def rerank(request, *, timeout):
            texts = json.loads(request.data)["texts"]
            memory.forget(ACCESS, second.id)
            return io.BytesIO(
                json.dumps([{"index": texts.index(second.content), "score": 0.99}]).encode()
            )

        monkeypatch.setattr("mem_plugin.infrastructure.models.clients.urlopen", rerank)
        result = memory.recall(ACCESS, "青禾", mode="keyword")
        assert not result.connections and [hit.node.id for hit in result.hits] == [first.id]
