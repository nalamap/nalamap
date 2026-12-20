"""Offline endpoint regressions for #334."""

import json
from unittest.mock import AsyncMock

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

from models.states import ExecutionPlan, PlanStep


class LoopModel(BaseChatModel):
    calls: int = 0
    tool: str = "metadata_search"
    finish_on: int = 26  # Fail safely if the limit disappears.
    fanout: int = 1

    @property
    def _llm_type(self):
        return "offline-loop"

    def bind_tools(self, tools, **kwargs):
        return self

    def _reply(self):
        self.calls += 1
        if self.calls == self.finish_on or self.calls > 25:
            return AIMessage(content="Finished")
        return AIMessage(
            content="",
            tool_calls=[
                {"name": self.tool, "args": {"query": "rivers"}, "id": f"{self.calls}-{i}"}
                for i in range(self.fanout)
            ],
        )

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=self._reply())])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        reply = self._reply()
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=reply.content, tool_calls=reply.tool_calls)
        )


@pytest.fixture
def model(monkeypatch):
    fake = LoopModel()
    monkeypatch.setenv("OPENAI_API_KEY", "dummy")
    monkeypatch.setattr("services.ai.openai.ChatOpenAI", lambda **kwargs: fake)
    return fake


def payload(planning=False):
    return {
        "query": "Find rivers",
        "messages": [],
        "geodata_layers": [],
        "geodata_last_results": [],
        "options": {
            "session_id": "loop-test",
            "geoserver_backends": [],
            "tools": [],
            "model_settings": {
                "model_provider": "openai",
                "model_name": "gpt-4o-mini",
                "max_tokens": 1000,
                "enable_dynamic_tools": False,
                "enable_planning": planning,
                "enable_parallel_tools": True,
            },
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["metadata_search", "missing_tool"])
async def test_chat_limit(async_client, model, tool):
    model.tool = tool
    response = await async_client.post("/api/chat", json=payload())
    assert response.status_code == 200
    assert model.calls == 25
    assert "limit" in response.json()["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_final_answer_at_limit_and_fresh_request(async_client, model):
    model.finish_on = 25
    for _ in range(2):
        model.calls = 0
        response = await async_client.post("/api/chat", json=payload())
        assert model.calls == 25
        assert response.json()["messages"][-1]["content"] == "Finished"


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_on", [None, 2, 25])
async def test_stream_budget(async_client, model, monkeypatch, finish_on):
    planning = finish_on is not None
    if planning:
        plan = ExecutionPlan(
            goal="Find and style rivers",
            steps=[
                PlanStep(step_number=i, title=title, description=title, tool_hint=title)
                for i, title in enumerate(["metadata_search", "style_map_layers"], 1)
            ],
        )
        monkeypatch.setattr("services.planner.create_execution_plan", AsyncMock(return_value=plan))
        model.finish_on = finish_on
    else:
        model.fanout = 2

    response = await async_client.post("/api/chat/stream", json=payload(planning))
    events = [
        (event.splitlines()[0][7:], json.loads(event.splitlines()[1][6:]))
        for event in response.text.split("\n\n")
        if event.startswith("event: ")
    ]
    assert model.calls == 25
    assert events[-1] == ("done", {"status": "model_call_limit"})
    assert events[-2][0] == "result"
    assert "limit" in events[-2][1]["messages"][-1]["content"]
    if planning:
        updates = [data for name, data in events if name == "plan_step_update"]
        # On continuation the planner assigns the next tool to step two.
        expected = "error" if finish_on == 2 else "skipped"
        assert updates[-1] == {"step_number": 2, "status": expected}
        assert not any(u["step_number"] == 2 and u["status"] == "complete" for u in updates)
    else:
        assert sum(name == "tool_start" for name, _ in events) == 50


@pytest.mark.asyncio
async def test_stream_cancel_and_retry(async_client, model):
    model.finish_on = 1
    await async_client.post("/api/chat/cancel", params={"session_id": "loop-test"})
    cancelled = await async_client.post("/api/chat/stream", json=payload())
    assert "event: cancelled" in cancelled.text
    assert '"status": "cancelled"' in cancelled.text
    assert "model_call_limit" not in cancelled.text

    model.calls = 0
    retry = await async_client.post("/api/chat/stream", json=payload())
    assert model.calls == 1
    assert '"status": "complete"' in retry.text
    assert "Finished" in retry.text
