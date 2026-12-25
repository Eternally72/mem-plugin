import asyncio
import json
from datetime import UTC, datetime, timedelta
from functools import partial
from unittest.mock import Mock

from httpx2 import ASGITransport, AsyncClient

from mem_plugin.engine.models import AccessContext
from mem_plugin.infrastructure.user_profile import UserProfileFile, resolve_run_profile
from mem_plugin.interfaces.http.app import create_app
from mem_plugin.interfaces.mcp.context import ToolIdentity

NOTE = "回测报告先列累计收益和最大回撤。"


def profile_app(path):
    credential = {
        "label": "trajectory:t01",
        "namespace": "scope-trajectory",
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
    }
    return create_app(
        Mock(),
        identity=ToolIdentity(AccessContext("owner", "local"), frozenset({"default"})),
        mcp_url="http://testserver/mcp",
        token="owner-token",
        resolve_scoped={"trajectory-token": credential}.get,
        user_profile=UserProfileFile(path),
    )


async def call(client, name, arguments=None, token="owner-token"):
    response = await client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        },
    )
    assert response.status_code == 200
    if response.headers["content-type"].startswith("text/event-stream"):
        return json.loads(
            next(line[6:] for line in response.text.splitlines() if line.startswith("data: "))
        )["result"]
    return response.json()["result"]


def test_profile_is_created_only_on_save_and_reused_across_sessions(tmp_path):
    path = tmp_path / "personal" / "USER.md"

    async def scenario():
        app = profile_app(path)
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            empty = await call(client, "memory.profile.get")
            assert empty["structuredContent"] == {"markdown": ""}
            assert not path.parent.exists()
            args = {"section": "工作偏好", "action": "add", "content": NOTE}
            saved = await call(client, "memory.profile.patch", args)
            expected = f"# 用户画像\n\n## 工作偏好\n\n- {NOTE}\n"
            assert saved["structuredContent"] == {"markdown": expected, "changed": True}
            before = path.stat().st_mtime_ns
            duplicate = await call(client, "memory.profile.patch", args)
            assert duplicate["structuredContent"] == {"markdown": expected, "changed": False}
            assert path.stat().st_mtime_ns == before

        app = profile_app(path)
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            snapshot = await call(client, "memory.profile.get")
            assert snapshot["structuredContent"] == {"markdown": expected}
            assert path.read_text(encoding="utf-8") == expected

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


def test_profile_patch_preserves_manual_markdown_and_rejects_stale_text(tmp_path):
    path = tmp_path / "USER.md"
    manual = "## 我的备注\n\n```markdown\n## 工作偏好\n- 这是示例。\n```\n\n保留这段。\n"
    original = f"# 用户画像\n\n## 工作偏好\n\n- {NOTE}\n\n{manual}"
    path.write_bytes(original.replace("\n", "\r\n").encode("utf-8"))
    app = profile_app(path)

    async def scenario():
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            args = {
                "section": "工作偏好",
                "action": "update",
                "old_content": NOTE,
                "content": "回测报告先列最大回撤。",
            }
            incomplete = {key: value for key, value in args.items() if key != "content"}
            rejected = await call(client, "memory.profile.patch", incomplete)
            assert rejected["isError"]
            assert "content is required for update" in rejected["content"][0]["text"]
            assert path.read_bytes() == original.replace("\n", "\r\n").encode("utf-8")
            updated = await call(client, "memory.profile.patch", args)
            expected = original.replace(NOTE, args["content"]).replace("\n", "\r\n")
            assert updated["structuredContent"] == {"markdown": expected, "changed": True}
            assert (await call(client, "memory.profile.patch", args))["isError"]
            assert path.read_bytes() == expected.encode("utf-8")
            removed = await call(
                client,
                "memory.profile.patch",
                {"section": "工作偏好", "action": "remove", "old_content": args["content"]},
            )
            remaining = ("# 用户画像\n\n" + manual).replace("\n", "\r\n")
            assert removed["structuredContent"] == {"markdown": remaining, "changed": True}
            assert path.read_bytes() == remaining.encode("utf-8")

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


def test_trajectory_credential_cannot_read_or_write_the_personal_profile(tmp_path):
    path = tmp_path / "USER.md"
    path.write_text(f"# 用户画像\n\n## 工作偏好\n\n- {NOTE}\n", encoding="utf-8")
    original = path.read_bytes()
    app = profile_app(path)

    async def scenario():
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            denied = await call(client, "memory.profile.get", token="trajectory-token")
            assert denied["isError"]
            assert NOTE not in json.dumps(denied, ensure_ascii=False)
            assert "access_denied" in denied["content"][0]["text"]
            denied = await call(
                client,
                "memory.profile.patch",
                {"section": "工作偏好", "action": "remove", "old_content": NOTE},
                token="trajectory-token",
            )
            assert denied["isError"]
            assert "access_denied" in denied["content"][0]["text"]
            assert path.read_bytes() == original
            assert not path.with_name("USER.md.lock").exists()

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


def test_run_profile_can_be_created_updated_and_read_only_by_its_credential(tmp_path):
    root = tmp_path / ".mem-plugin"
    path = root / "q04-a" / "USER.md"
    personal = root / "USER.md"
    root.mkdir()
    personal.write_text("# 私有画像", encoding="utf-8")
    expires = datetime.now(UTC) + timedelta(hours=1)
    records = {
        token: {
            "label": f"trajectory:{run_id}:{suffix * 16}",
            "namespace": "client_" + suffix * 32,
            "expires_at": expires,
        }
        for token, run_id, suffix in (("a", "q04-a", "a"), ("b", "q04-b", "b"), ("c", "q04-a", "c"))
    }
    app = create_app(
        Mock(),
        identity=ToolIdentity(AccessContext("owner", "local"), frozenset({"default"})),
        mcp_url="http://testserver/mcp",
        token="owner-token",
        resolve_scoped=records.get,
        user_profile=UserProfileFile(personal),
        run_profile=partial(resolve_run_profile, root),
    )

    async def scenario():
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            get = "memory.run_profile.get"
            patch = "memory.run_profile.patch"
            add = {"section": "工作偏好", "action": "add", "content": NOTE}
            assert (await call(client, get, token="a"))["structuredContent"]["markdown"] == ""
            assert not path.exists()
            assert (await call(client, patch, add, token="a"))["structuredContent"]["changed"]
            assert NOTE in path.read_text(encoding="utf-8")
            assert (await call(client, get, token="b"))["structuredContent"]["markdown"] == ""
            for token in ("owner-token", "c"):
                assert (await call(client, get, token=token))["isError"]
                assert (await call(client, patch, add, token=token))["isError"]
            updated = "先展示最大回撤，再列累计收益。"
            edit = dict(add, action="update", old_content=NOTE, content=updated)
            assert (await call(client, patch, edit, token="a"))["structuredContent"]["changed"]
            read_back = (await call(client, get, token="a"))["structuredContent"]["markdown"]
            assert read_back == path.read_text(encoding="utf-8")
            assert updated in read_back
            assert NOTE not in read_back
            assert not (root / "q04-b" / "USER.md").exists()
            assert personal.read_text(encoding="utf-8") == "# 私有画像"

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


def test_profile_keeps_handwritten_paragraphs_and_list_continuations_in_place(tmp_path):
    path = tmp_path / "USER.md"
    manual_entry = "- 每次汇报先讲异常。\n  异常情况另列一段。\n"
    original = "# 用户画像\n\n## 工作偏好\n\n" + manual_entry + "\n手写的补充说明。\n"
    path.write_text(original, encoding="utf-8")
    app = profile_app(path)

    async def scenario():
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            added = await call(
                client,
                "memory.profile.patch",
                {"section": "工作偏好", "action": "add", "content": NOTE},
            )
            assert added["structuredContent"]["markdown"] == original + f"\n- {NOTE}\n"
            denied = await call(
                client,
                "memory.profile.patch",
                {"section": "工作偏好", "action": "remove", "old_content": "每次汇报先讲异常。"},
            )
            assert denied["isError"]
            assert path.read_text(encoding="utf-8") == original + f"\n- {NOTE}\n"

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


def test_profile_does_not_treat_commented_markdown_as_a_section(tmp_path):
    path = tmp_path / "USER.md"
    example = "# 用户画像\n\n<!--\n## 工作偏好\n\n- 示例。\n-->\n"
    path.write_text(example, encoding="utf-8")
    app = profile_app(path)

    async def scenario():
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            added = await call(
                client,
                "memory.profile.patch",
                {"section": "工作偏好", "action": "add", "content": NOTE},
            )
            assert (
                added["structuredContent"]["markdown"] == example + f"\n## 工作偏好\n\n- {NOTE}\n"
            )

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


def test_search_suppresses_profile_conflicts_only_for_matching_file(tmp_path):
    from mem_plugin.bootstrap.container import create_note_service

    owner = AccessContext("owner", "local")
    namespace = "client_" + "b" * 32
    trajectory = AccessContext(namespace, namespace, namespace)
    token = {
        "label": "trajectory:toy:" + "b" * 16,
        "namespace": namespace,
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
    }
    personal = tmp_path / "USER.md"
    personal.write_text("- 饮品：用户手工选择")
    rotated = "client_" + "c" * 32
    next_token = {**token, "namespace": rotated, "label": "trajectory:toy:" + "c" * 16}
    env = {"EMBEDDING_ENABLED": "false"}
    with create_note_service(
        f"sqlite:///{tmp_path / 'db'}", environ=env, use_models=False
    ) as memory:
        memory.declare(owner, "饮品=红茶")
        memory.declare(trajectory, "饮品=绿茶")
        memory.record(AccessContext(rotated, rotated, rotated), "灰蓝色手册")
        app = create_app(
            memory,
            identity=ToolIdentity(owner, frozenset({"default"})),
            mcp_url="http://testserver/mcp",
            token="owner-token",
            resolve_scoped={"scope": token, "rotated": next_token}.get,
            user_profile=UserProfileFile(personal),
            run_profile=partial(resolve_run_profile, tmp_path),
        )

        async def scenario():
            async with (
                app.router.lifespan_context(app),
                AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://testserver"
                ) as client,
            ):
                args = {"query": "我的饮品偏好", "level": 2}
                result = await call(client, "memory.search", args)
                assert not result["structuredContent"]["profiles"]
                run = await call(client, "memory.search", args, "scope")
                (item,) = run["structuredContent"]["profiles"]
                assert item["signal"] == "饮品=绿茶"
                assert "用户手工选择" not in str(run)
                await call(
                    client,
                    "memory.run_profile.patch",
                    {"section": "长期约定", "action": "add", "content": "饮品=白水"},
                    "scope",
                )
                run = await call(client, "memory.search", args, "scope")
                assert not run["structuredContent"]["profiles"]
                fresh = await call(
                    client, "memory.search", {"query": "灰蓝色", "mode": "keyword"}, "rotated"
                )
                result = fresh["structuredContent"]
                assert result["memories"][0]["content"] == "灰蓝色手册"
                assert result["degraded_reasons"] == ["profile_unavailable"]
                assert not result["profiles"]
                assert (await call(client, "memory.run_profile.get", token="rotated"))["isError"]

        asyncio.run(asyncio.wait_for(scenario(), timeout=20))
