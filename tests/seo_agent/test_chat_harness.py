from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from src.agent.models import AgentEvent, AgentRun, RunStatus
from src.agent.providers.base import ModelChunk, ToolCall
from src.agent.providers.fake import FakeModelProvider
from src.agent.run_manager import RunManager
from src.agent.runtime.executor import AgentExecutor
from src.agent.tools.base import AgentTool, ToolResult, ToolRuntimeContext
from src.agent.tools.registry import ToolRegistry
from src.seo_agent.db.database import SeoAgentDatabase
from src.seo_agent.services.system import SeoAgentSystemService


async def _create_site(database: SeoAgentDatabase) -> str:
    site = await SeoAgentSystemService(database).create_site(
        name="Demo", domain="example.com", default_country="US", default_language="en-US",
        timezone="UTC",
    )
    return site["id"]


class CountingTool(AgentTool):
    name = "counting_tool"
    description = "count once"
    parameters_schema = {"type": "object", "properties": {}, "additionalProperties": False}
    render_hint = "table"

    def __init__(self) -> None:
        self.calls = 0

    async def execute(
        self,
        arguments: dict[str, Any],
        runtime: ToolRuntimeContext | None = None,
    ) -> ToolResult:
        self.calls += 1
        return ToolResult(
            success=True,
            data={
                "schema_version": "1.0",
                "capability": "test",
                "view_type": "table",
                "title": {"fallback": "测试数据"},
                "provenance": {"source": "test", "source_label": "Test"},
                "limitations": [],
                "columns": [{"key": "value", "title": "值"}],
                "rows": [{"value": 1}],
            },
        )


@pytest.mark.asyncio
async def test_chat_harness_persists_task_thread_run_event_checkpoint_and_summary(
    pg_url: str,
) -> None:
    from src.agent.harness.store import AgentChatHarnessStore

    database = SeoAgentDatabase(pg_url)
    await database.startup()
    store = AgentChatHarnessStore(database)
    try:
        site_id = await _create_site(database)
        created = await store.create_task_run(
            site_id=site_id,
            conversation_id="conversation_1",
            title="分析自然流量下降",
            user_intent="分析自然流量下降",
            messages=[{"role": "user", "content": "分析自然流量下降"}],
            model_provider="fake",
            model_name="fake-model",
        )
        assert created.task_id.startswith("agtask_")
        assert created.thread_id.startswith("chat_")
        assert created.run_id.startswith("run_")

        run = AgentRun(
            id=created.run_id,
            messages=[{"role": "user", "content": "分析自然流量下降"}],
            task_id=created.task_id,
            thread_id=created.thread_id,
            site_id=site_id,
            conversation_id="conversation_1",
        )
        run.status = RunStatus.RUNNING
        event = run.emit("stage.changed", {"stage": "calling_model"})
        await store.persist_event(run, event)
        await store.save_checkpoint(
            run,
            messages=run.messages,
            iteration=0,
            tool_count=0,
            pending_tool_calls=[],
            stage="calling_model",
            token_usage={"total_tokens": 12},
        )

        task = await store.get_task(created.task_id)
        detail = await store.get_run(created.run_id)
        assert task["status"] == "RUNNING"
        assert task["status_group"] == "running"
        assert detail["thread_id"] == created.thread_id
        assert detail["events"][0]["event_type"] == "stage.changed"
        assert detail["checkpoint"]["iteration"] == 0
        assert detail["checkpoint"]["survival_summary"]["objective"] == "分析自然流量下降"
        assert len(await store.list_tasks(site_id=site_id, status_group="running")) == 1
    finally:
        await database.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt_after_answer", [False, True])
async def test_tool_batch_waits_for_each_answer_on_the_original_calls(
    pg_url: str, interrupt_after_answer: bool,
) -> None:
    from src.agent.harness.persistence import StoreRunPersistence
    from src.agent.harness.store import AgentChatHarnessStore
    from src.agent.models import HumanInputAnswer

    class AskingTool(AgentTool):
        name = "check_detail"
        description = "Check a detail that needs a user answer"
        parameters_schema = {
            "type": "object", "properties": {"field": {"type": "string"}}, "required": ["field"],
        }

        def __init__(self) -> None:
            self.calls: list[tuple[str, str | None]] = []

        async def execute(
            self, arguments: dict[str, Any], runtime: ToolRuntimeContext | None = None,
        ) -> ToolResult:
            field = arguments["field"]
            resume = runtime.metadata.get("human_input_resume", {}) if runtime else {}
            answer = resume.get("answer")
            self.calls.append((field, answer))
            if answer is None:
                return ToolResult(success=True, metadata={
                    "human_input": {"questions": [f"请补充{field}"]},
                })
            return ToolResult(success=True, data={"field": field, "answer": answer})

    tool = AskingTool()
    registry = ToolRegistry([tool])
    database = SeoAgentDatabase(pg_url)
    await database.startup()
    store = AgentChatHarnessStore(database)
    try:
        created = await store.create_task_run(
            site_id=None, conversation_id="multiple-inputs", title="核对两项",
            user_intent="核对两项", messages=[{"role": "user", "content": "核对两项"}],
            model_provider="fake", model_name="fake-model",
        )
        run = await store.restore_run(created.run_id)
        planner = FakeModelProvider([[ModelChunk(tool_calls=[
            ToolCall("first", tool.name, {"field": "规格"}),
            ToolCall("second", tool.name, {"field": "预算"}),
        ], finish_reason="tool_calls")]])
        await AgentExecutor(planner, registry, persistence=StoreRunPersistence(store)).run(run)
        assert tool.calls == [("规格", None)]

        final_model = FakeModelProvider.text("两项已核对")
        for call_id, field, answer in [("first", "规格", "200ml"), ("second", "预算", "800 元")]:
            assert run.status == RunStatus.WAITING_FOR_INPUT
            waiting = run.events[-1]
            assert waiting.type == "run.waiting_for_input"
            assert waiting.payload["tool_call_id"] == call_id
            assert waiting.payload["questions"] == [f"请补充{field}"]
            await store.submit_input(run.id, HumanInputAnswer(
                request_id=waiting.payload["request_id"], answer=answer,
            ))
            run = await store.restore_run(created.run_id, mark_recovering=False)
            if interrupt_after_answer and call_id == "first":
                persistence = StoreRunPersistence(store)

                async def pause_after_receipt(current: AgentRun, event: AgentEvent) -> None:
                    await store.persist_event(current, event)
                    if event.type == "tool.completed":
                        current.request_pause()
                        raise asyncio.CancelledError

                persistence.persist_event = pause_after_receipt  # type: ignore[method-assign]
                with pytest.raises(asyncio.CancelledError):
                    await AgentExecutor(final_model, registry, persistence=persistence).run(run)
                run = await store.restore_run(created.run_id)
            await AgentExecutor(
                final_model, registry, persistence=StoreRunPersistence(store),
            ).run(run)

        assert tool.calls == [("规格", None), ("规格", "200ml"), ("预算", None), ("预算", "800 元")]
        assert run.status == RunStatus.COMPLETED and final_model.calls == 1
        assert [e.payload["tool_call_id"] for e in run.events if e.type == "tool.started"] == [
            "first", "first", "second", "second",
        ]
        call_index = next(i for i, message in enumerate(run.messages) if message.get("tool_calls"))
        replies = run.messages[call_index + 1:call_index + 3]
        assert [message["tool_call_id"] for message in replies] == ["first", "second"]
        assert [json.loads(message["content"])["data"]["answer"] for message in replies] == [
            "200ml", "800 元",
        ]
    finally:
        await database.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("before_checkpoint", [False, True])
async def test_restart_resumes_after_completed_tool_without_repeating_it(
    pg_url: str, before_checkpoint: bool,
) -> None:
    from src.agent.harness.persistence import StoreRunPersistence
    from src.agent.harness.store import AgentChatHarnessStore

    database = SeoAgentDatabase(pg_url)
    await database.startup()
    store = AgentChatHarnessStore(database)
    site_id = await _create_site(database)
    created = await store.create_task_run(
        site_id=site_id,
        conversation_id="conversation_1",
        title="恢复测试",
        user_intent="查询一次工具后继续",
        messages=[{"role": "user", "content": "查询一次工具后继续"}],
        model_provider="fake",
        model_name="fake-model",
    )
    tool = CountingTool()
    registry = ToolRegistry([tool])
    manager = RunManager()
    run = manager.create_run(
        [{"role": "user", "content": "查询一次工具后继续"}],
        run_id=created.run_id,
        task_id=created.task_id,
        thread_id=created.thread_id,
        site_id=site_id,
        conversation_id="conversation_1",
    )
    first_provider = FakeModelProvider(
        [
            [
                ModelChunk(
                    tool_calls=[ToolCall(id="call_1", name="counting_tool", arguments={})],
                    finish_reason="tool_calls",
                )
            ],
            [ModelChunk(text="不会到达"), ModelChunk(finish_reason="stop")],
        ]
    )
    persistence = StoreRunPersistence(store)

    original_checkpoint = persistence.save_checkpoint
    original_event = persistence.persist_event

    async def pause_after_tool(*args: Any, **kwargs: Any) -> None:
        await original_checkpoint(*args, **kwargs)
        if kwargs.get("stage") == "tool_completed":
            run.request_pause()
            raise asyncio.CancelledError

    async def pause_after_receipt(run: AgentRun, event: AgentEvent) -> None:
        await original_event(run, event)
        if event.type == "tool.completed":
            run.request_pause()
            raise asyncio.CancelledError

    if before_checkpoint:
        persistence.persist_event = pause_after_receipt  # type: ignore[method-assign]
    else:
        persistence.save_checkpoint = pause_after_tool  # type: ignore[method-assign]
    first_task = asyncio.create_task(
        AgentExecutor(first_provider, registry, persistence=persistence).run(run)
    )
    with pytest.raises(asyncio.CancelledError):
        await first_task
    assert tool.calls == 1

    await database.shutdown()
    database = SeoAgentDatabase(pg_url)
    await database.startup()
    store = AgentChatHarnessStore(database)
    restored = await store.restore_run(created.run_id)
    assert restored.status == RunStatus.RECOVERING
    assert bool(restored.pending_tool_calls) == before_checkpoint
    assert any(message.get("role") == "tool" for message in restored.messages) != before_checkpoint

    second_provider = FakeModelProvider(
        [[ModelChunk(text="基于已有工具结果完成。"), ModelChunk(finish_reason="stop")]]
    )
    await AgentExecutor(
        second_provider,
        registry,
        persistence=StoreRunPersistence(store),
    ).run(restored)

    assert restored.status == RunStatus.COMPLETED
    assert tool.calls == 1
    assert restored.tool_count == 1
    assert sum(event.type == "tool.completed" for event in restored.events) == 1
    assert second_provider.calls == 1
    final = await store.get_run(created.run_id)
    assert final["status"] == "COMPLETED"
    assert final["task_status"] == "COMPLETED"
    await database.shutdown()


def test_survival_summary_compacts_long_context_without_losing_current_turn() -> None:
    from src.agent.harness.summary import build_survival_summary, compact_model_context

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "SEO system"},
        *[
            {
                "role": "user" if index % 2 == 0 else "assistant",
                "content": f"历史消息 {index} " + "x" * 200,
            }
            for index in range(20)
        ],
        {"role": "user", "content": "检查当前首页 TDK"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_meta",
                    "type": "function",
                    "function": {"name": "seo_page_metadata", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_meta",
            "name": "seo_page_metadata",
            "content": '{"success":true,"data":{"title":{"fallback":"页面元信息"},"checks":[]}}',
        },
    ]
    events = [
        {
            "type": "tool.completed",
            "payload": {
                "tool_call_id": "call_meta",
                "name": "seo_page_metadata",
                "result": {
                    "success": True,
                    "data": {
                        "title": {"fallback": "页面元信息检查"},
                        "provenance": {"source_label": "页面源 HTML"},
                        "checks": [{"label": "Title", "value": "Example"}],
                        "limitations": ["不执行 JavaScript"],
                    },
                },
            },
        }
    ]
    summary = build_survival_summary(
        messages=messages,
        events=events,
        stage="tool_completed",
        token_usage={"total_tokens": 9000},
    )
    compacted = compact_model_context(
        messages,
        summary,
        message_limit=8,
        character_limit=1200,
    )

    assert summary.objective == "检查当前首页 TDK"
    assert summary.completed_tools[0]["name"] == "seo_page_metadata"
    assert any("Example" in fact for fact in summary.confirmed_facts)
    assert "不执行 JavaScript" in summary.limitations
    assert compacted[0]["role"] == "system"
    assert "Survival Summary" in compacted[1]["content"]
    assert any(message.get("content") == "检查当前首页 TDK" for message in compacted)
    assert any(message.get("role") == "tool" for message in compacted)
    assert len(compacted) < len(messages)
    assert sum(len(json.dumps(item, ensure_ascii=False)) for item in compacted) <= 1200
    tool_message = next(item for item in compacted if item.get("role") == "tool")
    assert tool_message == messages[-1]


@pytest.mark.parametrize("oversized_arguments", [False, True])
def test_compaction_keeps_user_constraints_and_whole_tool_call_groups(oversized_arguments) -> None:
    from src.agent.harness.summary import SurvivalSummary, compact_model_context

    confirmed_budget = {"role": "user", "content": "采购预算已确认 2800 元。"}
    current_user = {"role": "user", "content": "请按新的报价再核算一次。"}
    quote_call = {
        "id": "quote",
        "type": "function",
        "function": {
            "name": "shopping_compare_quotes",
            "arguments": json.dumps({"note": "长报价" * 20_000} if oversized_arguments else {}),
        },
    }
    verification_call = {
        "id": "verification",
        "type": "function",
        "function": {"name": "check_catalog", "arguments": "{}"},
    }
    quote_reply = {
        "role": "tool",
        "name": "shopping_compare_quotes",
        "tool_call_id": "quote",
        "content": json.dumps({"success": True, "data": {
            "budget_cny": "2800.00",
            "quotes": [{
                "supplier": "甲商家",
                "actual_quantity": 60,
                "known_subtotal_cny": "1284.75",
                "total_cny": None,
                "fees": {"shipping_cny": None},
                "evidence": "报价材料" * 13_000,
            }],
        }}, ensure_ascii=False),
    }
    verification_reply = {
        "role": "tool", "name": "check_catalog", "tool_call_id": "verification",
        "content": '{"success":true}',
    }
    messages = [
        {"role": "system", "content": "采购指引"},
        confirmed_budget,
        *[{"role": "assistant", "content": f"历史回复 {index}"} for index in range(24)],
        current_user,
        {"role": "assistant", "content": None, "tool_calls": [quote_call, verification_call]},
        quote_reply,
        verification_reply,
    ]
    compacted = compact_model_context(messages, SurvivalSummary())
    assert confirmed_budget in compacted and current_user in compacted
    assert len(compacted) <= 24
    assert sum(len(json.dumps(item, ensure_ascii=False)) for item in compacted) <= 50_000
    calls = [message["tool_calls"] for message in compacted if "tool_calls" in message]
    replies = [message for message in compacted if message["role"] == "tool"]
    if oversized_arguments:
        assert calls == replies == []
    else:
        assert calls == [[quote_call, verification_call]]
        assert [item["tool_call_id"] for item in replies] == ["quote", "verification"]
        [row] = json.loads(replies[0]["content"])["data"]["quotes"]
        assert row["known_subtotal_cny"] == "1284.75"
        assert row["total_cny"] is None and row["fees"]["shipping_cny"] is None
        assert row["actual_quantity"] == 60
        assert len(row["evidence"]) < 1000
    assert len(json.loads(quote_reply["content"])["data"]["quotes"][0]["evidence"]) == 52_000


@pytest.mark.asyncio
async def test_durable_chat_api_exposes_task_and_run_status(pg_url: str, monkeypatch) -> None:
    from httpx import ASGITransport, AsyncClient

    from src.agent.harness.store import AgentChatHarnessStore
    from src.api.routes.workspace import conversations as route
    from src.seo_agent import specialist as seo_specialist
    from src.server import app

    database = SeoAgentDatabase(pg_url)
    await database.startup()
    system = SeoAgentSystemService(database)
    site = await system.create_site(
        name="Demo",
        domain="example.com",
        default_country="US",
        default_language="en-US",
        timezone="UTC",
    )
    store = AgentChatHarnessStore(database)
    monkeypatch.setattr(route, "seo_agent_system_service", system)
    monkeypatch.setattr(route, "seo_chat_harness_store", store)
    monkeypatch.setattr(seo_specialist, "configured_citation_client", lambda *_: None)
    monkeypatch.setattr(route, "build_conversation_model", lambda: FakeModelProvider.text("完成"))

    class LiveFacade:
        def live_capabilities(self) -> set[Any]:
            from src.models.common import Capability

            return {Capability.SEARCH_METRICS}

        async def query_live(self, **kwargs: Any) -> dict[str, Any]:
            return {"meta": {}, "data": {}}

    monkeypatch.setattr(route, "facade", LiveFacade())
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            created = await client.post(
                "/api/v1/seo-agent/chat/runs",
                json={
                    "site_id": site["id"],
                    "conversation_id": "conversation_1",
                    "messages": [{"role": "user", "content": "分析当前站点"}],
                },
            )
            assert created.status_code == 201
            payload = created.json()
            assert payload["task_id"].startswith("agtask_")
            assert payload["thread_id"].startswith("chat_")
            events = await client.get(payload["events_url"])
            tasks = await client.get(
                "/api/v1/seo-agent/chat/tasks",
                params={"site_id": site["id"], "status_group": "ended"},
            )
            detail = await client.get(f"/api/v1/seo-agent/chat/runs/{payload['run_id']}")

        assert events.status_code == 200
        assert "event: run.completed" in events.text
        assert tasks.status_code == 200
        assert tasks.json()[0]["id"] == payload["task_id"]
        assert tasks.json()[0]["status_group"] == "ended"
        assert tasks.json()[0]["prompt_version"] == "seo-chat-v1"
        assert tasks.json()[0]["prompt_hash"]
        assert tasks.json()[0]["available_tools"] == ["seo_search_metrics"]
        assert detail.status_code == 200
        assert detail.json()["checkpoint"]["stage"] == "completed"
        assert detail.json()["task_status"] == "COMPLETED"
    finally:
        await database.shutdown()


@pytest.mark.asyncio
async def test_recovery_service_loads_pending_runs_for_scheduler(pg_url: str) -> None:
    from src.agent.harness.store import AgentChatHarnessStore
    from src.agent.run_manager import RunManager
    from src.seo_agent.chat.service import SeoChatRecoveryService

    database = SeoAgentDatabase(pg_url)
    await database.startup()
    site_id = await _create_site(database)
    store = AgentChatHarnessStore(database)
    created = await store.create_task_run(
        site_id=site_id,
        conversation_id="conversation_1",
        title="待恢复",
        user_intent="待恢复",
        messages=[{"role": "user", "content": "待恢复"}],
        model_provider="fake",
        model_name="fake-model",
    )
    manager = RunManager()
    service = SeoChatRecoveryService(store, manager)
    scheduled: list[str] = []

    async def schedule(run: AgentRun) -> None:
        scheduled.append(run.id)

    result = await service.recover_active(schedule)

    assert result == {"recovered": 1, "blocked": 0}
    assert scheduled == [created.run_id]
    assert manager.get(created.run_id) is not None
    assert manager.get(created.run_id).status == RunStatus.RECOVERING
    await database.shutdown()


@pytest.mark.asyncio
async def test_store_does_not_persist_streaming_token_deltas(pg_url: str) -> None:
    from src.agent.harness.store import AgentChatHarnessStore

    database = SeoAgentDatabase(pg_url)
    await database.startup()
    site_id = await _create_site(database)
    store = AgentChatHarnessStore(database)
    created = await store.create_task_run(
        site_id=site_id,
        conversation_id="conversation_1",
        title="delta",
        user_intent="delta",
        messages=[{"role": "user", "content": "delta"}],
        model_provider="fake",
        model_name="fake",
    )
    run = AgentRun(
        id=created.run_id,
        messages=[{"role": "user", "content": "delta"}],
        task_id=created.task_id,
        thread_id=created.thread_id,
        site_id=site_id,
    )
    await store.persist_event(run, run.emit("message.delta", {"delta": "一"}))
    await store.persist_event(run, run.emit("message.completed", {"content": "一"}))

    detail = await store.get_run(created.run_id)
    assert [event["event_type"] for event in detail["events"]] == ["message.completed"]
    await database.shutdown()


@pytest.mark.asyncio
async def test_concurrent_resume_requests_schedule_only_one_retry(pg_url: str, monkeypatch) -> None:
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from src.agent.harness.store import AgentChatHarnessStore
    from src.api.routes.workspace import conversations as chat

    database = SeoAgentDatabase(pg_url)
    await database.startup()
    try:
        store = AgentChatHarnessStore(database)
        created = await store.create_task_run(
            conversation_id="retry",
            title="检查首页",
            user_intent="检查首页",
            messages=[{"role": "user", "content": "检查首页"}],
            model_name="test",
            model_provider="test",
        )
        await store.mark_recovery_blocked(created.run_id, "测试依赖暂不可用")
        scheduled = []

        async def record_schedule(run: AgentRun) -> None:
            scheduled.append(run.id)

        monkeypatch.setattr(chat, "seo_chat_harness_store", store)
        monkeypatch.setattr(chat, "run_manager", RunManager())
        monkeypatch.setattr(chat, "_schedule_restored_run", record_schedule)
        app = FastAPI()
        app.include_router(chat.router, prefix="/api/v1")
        path = f"/api/v1/chat/runs/{created.run_id}/resume"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            first, second = await asyncio.gather(client.post(path), client.post(path))
            assert sorted([first.status_code, second.status_code]) == [200, 409]
            assert scheduled == [created.run_id]
    finally:
        await database.shutdown()


@pytest.mark.asyncio
async def test_concurrent_event_streams_receive_the_same_live_events(monkeypatch) -> None:
    from src.api.routes.workspace import conversations as route

    manager = RunManager()
    monkeypatch.setattr(route, "run_manager", manager)
    run = manager.create_run([])
    run.status = RunStatus.RUNNING
    run.emit("run.started")
    streams = [route._event_stream(run.id), route._event_stream(run.id)]
    try:
        for stream in streams:
            assert "event: run.started" in await anext(stream)
        readers = [asyncio.create_task(anext(stream)) for stream in streams]
        await asyncio.sleep(0)
        run.emit("message.delta", {"delta": "阶段证据"})
        frames = await asyncio.wait_for(asyncio.gather(*readers), timeout=1)
        assert frames[0] == frames[1]
        assert "event: message.delta" in frames[0]
        run.emit("message.completed", {"content": "阶段证据"})
        run.status = RunStatus.COMPLETED
        run.emit("run.completed")
        for stream in streams:
            async with asyncio.timeout(1):
                frames = [frame async for frame in stream]
            assert [frame.split("event: ")[1].splitlines()[0] for frame in frames] == [
                "message.completed", "run.completed",
            ]
    finally:
        await asyncio.gather(*(stream.aclose() for stream in streams))


@pytest.mark.asyncio
async def test_event_stream_reconnect_replays_only_stable_events_after_cursor() -> None:
    from datetime import UTC, datetime

    from src.agent.models import AgentEvent
    from src.api.routes.workspace import conversations as route

    run_id = "run_reconnect_cursor"
    run = AgentRun(
        id=run_id,
        messages=[],
        status=RunStatus.COMPLETED,
        sequence=6,
        events=[
            AgentEvent(
                event_id="evt_1",
                run_id=run_id,
                type="run.started",
                sequence=1,
                created_at=datetime.now(UTC),
                payload={"status": "running"},
            ),
            AgentEvent(
                event_id="evt_2",
                run_id=run_id,
                type="tool.completed",
                sequence=2,
                created_at=datetime.now(UTC),
                payload={"tool_call_id": "tool_1", "name": "seo_page_metadata"},
            ),
            AgentEvent(
                event_id="evt_3",
                run_id=run_id,
                type="message.delta",
                sequence=3,
                created_at=datetime.now(UTC),
                payload={"delta": "旧"},
            ),
            AgentEvent(
                event_id="evt_4",
                run_id=run_id,
                type="message.delta",
                sequence=4,
                created_at=datetime.now(UTC),
                payload={"delta": "文本"},
            ),
            AgentEvent(
                event_id="evt_5",
                run_id=run_id,
                type="message.completed",
                sequence=5,
                created_at=datetime.now(UTC),
                payload={"content": "完整答案"},
            ),
            AgentEvent(
                event_id="evt_6",
                run_id=run_id,
                type="run.completed",
                sequence=6,
                created_at=datetime.now(UTC),
                payload={"status": "completed"},
            ),
        ],
    )
    route.run_manager.register(run)

    frames = [frame async for frame in route._event_stream(run_id, after_sequence=2)]
    payload = "".join(frames)

    assert "message.delta" not in payload
    assert "message.completed" in payload
    assert "run.completed" in payload
    assert "id: 5" in payload
    assert "id: 6" in payload


@pytest.mark.asyncio
async def test_events_endpoint_accepts_last_event_id_header() -> None:
    from datetime import UTC, datetime

    from httpx import ASGITransport, AsyncClient

    from src.agent.models import AgentEvent
    from src.api.routes.workspace import conversations as route
    from src.server import app

    run_id = "run_last_event_header"
    route.run_manager.register(
        AgentRun(
            id=run_id,
            messages=[],
            status=RunStatus.COMPLETED,
            sequence=4,
            events=[
                AgentEvent(
                    event_id="evt_h1",
                    run_id=run_id,
                    type="run.started",
                    sequence=1,
                    created_at=datetime.now(UTC),
                    payload={"status": "running"},
                ),
                AgentEvent(
                    event_id="evt_h2",
                    run_id=run_id,
                    type="tool.completed",
                    sequence=2,
                    created_at=datetime.now(UTC),
                    payload={"tool_call_id": "tool_1", "name": "seo_page_metadata"},
                ),
                AgentEvent(
                    event_id="evt_h3",
                    run_id=run_id,
                    type="message.completed",
                    sequence=3,
                    created_at=datetime.now(UTC),
                    payload={"content": "完整答案"},
                ),
                AgentEvent(
                    event_id="evt_h4",
                    run_id=run_id,
                    type="run.completed",
                    sequence=4,
                    created_at=datetime.now(UTC),
                    payload={"status": "completed"},
                ),
            ],
        )
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            f"/api/v1/seo-agent/chat/runs/{run_id}/events",
            headers={"Last-Event-ID": "2"},
        )

    assert response.status_code == 200
    assert "id: 1" not in response.text
    assert "id: 2" not in response.text
    assert "id: 3" in response.text
    assert "id: 4" in response.text
