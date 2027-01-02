"""Offline endpoint regressions for #334 (model-call limit), #344 (empty replies) and #346
(tool exceptions)."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.errors import GraphInterrupt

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


def sse_events(text):
    return [
        (event.splitlines()[0][7:], json.loads(event.splitlines()[1][6:]))
        for event in text.split("\n\n")
        if event.startswith("event: ")
    ]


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
    events = sse_events(response.text)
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


@pytest.fixture
def stream_agent(monkeypatch, model):
    agent = Mock()
    monkeypatch.setattr(
        "services.single_agent.create_geo_agent", AsyncMock(return_value=(agent, model))
    )
    monkeypatch.setattr("api.nalamap.SSE_KEEPALIVE_INTERVAL", 0.005)
    return agent


def end_event(**output):
    return {
        "event": "on_chain_end",
        "name": "GeoAgent",
        "data": {"output": {"messages": [AIMessage(content="Finished")], **output}},
    }


@pytest.mark.asyncio
async def test_slow_stream_survives_keepalives(async_client, stream_agent):
    async def events(*args, **kwargs):
        yield {"event": "on_tool_start", "name": "slow", "data": {}}
        await asyncio.sleep(0.04)
        yield end_event()

    stream_agent.astream_events = events
    response = await async_client.post("/api/chat/stream", json=payload())
    assert response.text.count(": keepalive") >= 2
    assert "event: result" in response.text
    assert "Finished" in response.text
    assert '"status": "complete"' in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [True, False])
async def test_stream_failure_never_reports_success(async_client, stream_agent, timeout):
    async def events(*args, **kwargs):
        yield {"event": "on_tool_start", "name": "slow", "data": {}}
        if timeout:
            raise TimeoutError("tool timed out")

    stream_agent.astream_events = events
    response = await async_client.post("/api/chat/stream", json=payload())
    assert "event: error" in response.text
    assert '"status": "error"' in response.text
    assert '"status": "complete"' not in response.text
    if timeout:
        assert "tool timed out" in response.text


@pytest.mark.asyncio
async def test_cancel_during_keepalive_closes_read(async_client, stream_agent):
    closed = asyncio.Event()

    async def events(*args, **kwargs):
        from api.nalamap import cancel_chat_request

        try:
            await cancel_chat_request("loop-test")
            await asyncio.sleep(1)
            pytest.fail("Pending read survived cancellation")
            yield end_event()
        finally:
            closed.set()

    stream_agent.astream_events = events
    response = await async_client.post("/api/chat/stream", json=payload())
    assert closed.is_set()
    assert '"status": "cancelled"' in response.text
    assert "event: result" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [True, False])
@pytest.mark.parametrize("streaming", [True, False])
async def test_intermediate_results(
    async_client,
    stream_agent,
    sample_river_layer,
    sample_building_layer,
    sample_park_layer,
    stopped,
    streaming,
):
    def invoke(*args, context, **kwargs):
        context.stopped = stopped
        return dict(
            messages=[AIMessage(content="Finished")],
            geodata_results=[sample_river_layer],
            geodata_last_results=[sample_park_layer, sample_river_layer, sample_building_layer],
        )

    async def events(*args, **kwargs):
        yield end_event(**invoke(*args, **kwargs))

    stream_agent.astream_events = events
    stream_agent.invoke = invoke
    body = payload()
    body["geodata_last_results"] = [sample_park_layer.model_dump(mode="json")]
    if streaming:
        response = await async_client.post("/api/chat/stream", json=body)
        result = json.loads(response.text.split("event: result\ndata: ")[1].splitlines()[0])
    else:
        response = await async_client.post("/api/chat", json=body)
        result = response.json()
    expected = [sample_river_layer.id]
    if stopped:
        expected.append(sample_building_layer.id)
    assert [obj["id"] for obj in result["geodata_results"]] == expected


class ScriptedModel(BaseChatModel):
    """Replies from a script, then "Finished"; records every model input."""

    replies: list = []
    inputs: list = []

    @property
    def _llm_type(self):
        return "offline-scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _reply(self, messages):
        self.inputs.append(list(messages))
        return AIMessage(**(self.replies.pop(0) if self.replies else {"content": "Finished"}))

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=self._reply(messages))])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        reply = self._reply(messages)
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content=reply.content,
                tool_calls=reply.tool_calls,
                invalid_tool_calls=reply.invalid_tool_calls,
                additional_kwargs=reply.additional_kwargs,
            )
        )


@pytest.fixture
def scripted(monkeypatch):
    fake = ScriptedModel()
    monkeypatch.setenv("OPENAI_API_KEY", "dummy")
    monkeypatch.setattr("services.ai.openai.ChatOpenAI", lambda **kwargs: fake)
    return fake


TOOL_CALL = {
    "content": "",
    "tool_calls": [{"name": "metadata_search", "args": {"query": "rivers"}, "id": "t1"}],
}
EMPTY_REPLIES = {
    "empty": [{"content": ""}],
    "whitespace": [{"content": " \n"}],
    # The frontend's String.trim() strips U+FEFF; Python's str.strip() does not.
    "byte_order_mark": [{"content": "\ufeff"}],
    "reasoning_only": [{"content": [{"type": "reasoning", "reasoning": "Thinking"}]}],
    # Streamed "{" would merge into a valid call with {} args, so use args that stay invalid.
    "invalid_tool_call": [
        {
            "content": "",
            "invalid_tool_calls": [
                {"name": "metadata_search", "args": "not json", "id": "bad", "error": "Bad JSON"}
            ],
        }
    ],
    "after_tool_call": [TOOL_CALL, {"content": ""}],
}


def visible_ai_text(messages):
    """What the frontend shows: AI messages with non-blank string content."""
    return [
        m["content"]
        for m in messages
        if m["type"] == "ai" and isinstance(m["content"], str) and m["content"].strip()
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("reply", EMPTY_REPLIES)
async def test_empty_reply_gets_visible_answer(async_client, scripted, reply, streaming):
    from services.single_agent import EMPTY_REPLY_MESSAGE

    scripted.replies = [dict(r) for r in EMPTY_REPLIES[reply]]
    if streaming:
        response = await async_client.post("/api/chat/stream", json=payload())
        events = sse_events(response.text)
        assert events[-1] == ("done", {"status": "complete"})
        assert "error" not in [name for name, _ in events]
        messages = dict(events)["result"]["messages"]
    else:
        response = await async_client.post("/api/chat", json=payload())
        assert response.status_code == 200
        messages = response.json()["messages"]

    assert len(scripted.inputs) == len(EMPTY_REPLIES[reply])
    assert messages[-1]["content"] == EMPTY_REPLY_MESSAGE
    assert visible_ai_text(messages) == [EMPTY_REPLY_MESSAGE]


@pytest.mark.asyncio
async def test_plan_continuation_after_empty_reply(async_client, scripted, monkeypatch):
    from services.single_agent import EMPTY_REPLY_MESSAGE

    plan = ExecutionPlan(
        goal="Find and style rivers",
        steps=[
            PlanStep(step_number=i, title=title, description=title, tool_hint=title)
            for i, title in enumerate(["metadata_search", "style_map_layers"], 1)
        ],
    )
    monkeypatch.setattr("services.planner.create_execution_plan", AsyncMock(return_value=plan))
    scripted.replies = [{"content": ""}]

    response = await async_client.post("/api/chat/stream", json=payload(planning=True))
    events = sse_events(response.text)
    assert events[-1] == ("done", {"status": "complete"})
    shown = visible_ai_text(dict(events)["result"]["messages"])
    assert shown[0] == EMPTY_REPLY_MESSAGE
    assert shown[-1] == "Finished"

    # Providers such as Anthropic reject an empty assistant turn in the history.
    assert len(scripted.inputs) > 1
    for model_input in scripted.inputs:
        for message in model_input:
            if isinstance(message, AIMessage) and not message.tool_calls:
                assert message.text.strip()


REFUSAL = "I can't help with that."


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "reply",
    [
        {"content": "", "additional_kwargs": {"refusal": REFUSAL}},
        {"content": [{"type": "refusal", "refusal": REFUSAL}]},
    ],
    ids=["chat_completions", "responses_api"],
)
async def test_refusal_text_reaches_the_user(async_client, scripted, reply, streaming):
    scripted.replies = [reply]
    if streaming:
        response = await async_client.post("/api/chat/stream", json=payload())
        messages = dict(sse_events(response.text))["result"]["messages"]
    else:
        response = await async_client.post("/api/chat", json=payload())
        messages = response.json()["messages"]
    assert messages[-1]["content"] == REFUSAL


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        [{"type": "text", "text": "Answer"}],
        [{"type": "reasoning", "reasoning": "Thinking"}, {"type": "text", "text": "Answer"}],
    ],
    ids=["text_block", "reasoning_and_text"],
)
async def test_content_block_answer_is_kept(async_client, scripted, content):
    from services.single_agent import EMPTY_REPLY_MESSAGE

    scripted.replies = [{"content": content}]
    response = await async_client.post("/api/chat", json=payload())
    assert response.json()["messages"][-1]["content"] != EMPTY_REPLY_MESSAGE
    assert "Answer" in json.dumps(response.json()["messages"][-1]["content"])

    scripted.replies = [{"content": content}]
    response = await async_client.post("/api/chat/stream", json=payload())
    assert visible_ai_text(dict(sse_events(response.text))["result"]["messages"]) == ["Answer"]


@pytest.mark.asyncio
async def test_empty_reply_log_names_the_request(async_client, scripted, caplog):
    scripted.replies = [{"content": "", "response_metadata": {"model_name": "gpt-4o-mini"}}]
    with caplog.at_level("WARNING", logger="services.single_agent"):
        await async_client.post("/api/chat", json=payload())
    [record] = [r for r in caplog.records if "empty reply" in r.getMessage()]
    assert "session: loop-test" in record.getMessage()
    assert "model: gpt-4o-mini" in record.getMessage()


NOMINATIM = "geocode_using_nominatim_to_geostate"
TOOL_FAILURES = {
    "connection_error": "requests.ConnectionError",
    "http_error": "requests.HTTPError",
    "timeout": "TimeoutError",
}


def tool_failure(kind):
    import requests

    if kind == "connection_error":
        return requests.ConnectionError(
            "HTTPSConnectionPool(host='nominatim.openstreetmap.org', port=443): Max retries "
            "exceeded with url: /search?q=Berlin&key=secret-key"
        )
    return TimeoutError("The read operation timed out")


def fail_nominatim(monkeypatch, kind):
    def get(*args, **kwargs):
        if kind == "http_error":
            import requests

            response = requests.Response()
            response.status_code = 503
            response.url = "https://nominatim.openstreetmap.org/search?q=Berlin&key=secret-key"
            return response
        raise tool_failure(kind)

    monkeypatch.setattr("services.tools.geocoding.requests.get", get)


def tool_results(model_input):
    return {m.tool_call_id: m for m in model_input if isinstance(m, ToolMessage)}


async def chat_messages(async_client, streaming):
    if streaming:
        response = await async_client.post("/api/chat/stream", json=payload())
        events = sse_events(response.text)
        assert "error" not in [name for name, _ in events]
        assert events[-1] == ("done", {"status": "complete"})
        return dict(events)["result"]["messages"], events
    response = await async_client.post("/api/chat", json=payload())
    assert response.status_code == 200
    return response.json()["messages"], []


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("kind", TOOL_FAILURES)
async def test_tool_exception_reaches_the_model(
    async_client, scripted, monkeypatch, kind, streaming
):
    fail_nominatim(monkeypatch, kind)
    call = {"name": NOMINATIM, "args": {"query": "Berlin"}, "id": "g1"}
    scripted.replies = [{"content": "", "tool_calls": [call]}]

    messages, events = await chat_messages(async_client, streaming)

    # The model gets the failure and answers the user.
    assert len(scripted.inputs) == 2
    result = tool_results(scripted.inputs[1])["g1"]
    assert result.status == "error"
    assert TOOL_FAILURES[kind].split(".")[-1] in result.content
    assert "secret-key" not in result.content
    assert visible_ai_text(messages)[-1] == "Finished"
    if streaming:
        [tool_start] = [data for name, data in events if name == "tool_start"]
        [tool_end] = [data for name, data in events if name == "tool_end"]
        assert tool_end["tool"] == NOMINATIM
        assert tool_end["run_id"] and tool_end["run_id"] == tool_start["run_id"]
        assert tool_end["error"].startswith(TOOL_FAILURES[kind].split(".")[-1])
        assert len(tool_end["error"]) <= 150 and "secret-key" not in tool_end["error"]
        # The metrics of the result event report the failure too, without the credential.
        [error] = dict(events)["result"]["metrics"]["errors"]
        assert error["type"] == "tool" and error["error"]
        assert "secret-key" not in json.dumps(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["unexpected_error", "api_error", "model_error"])
async def test_stream_error_event_has_no_credentials(async_client, stream_agent, kind):
    import httpx
    import openai

    text = "failed for https://user:hidden-pw@h.example/x?api_key=hidden-key"
    request = httpx.Request("POST", "https://h.example/x")
    error = {
        "unexpected_error": RuntimeError(text),
        "api_error": openai.APIError(text, request=request, body=None),
        "model_error": openai.InternalServerError(
            text, response=httpx.Response(500, request=request), body=None
        ),
    }[kind]

    async def fail(*args, **kwargs):
        yield {"event": "on_tool_start", "name": "slow", "data": {}}
        raise error

    stream_agent.astream_events = fail
    response = await async_client.post("/api/chat/stream", json=payload())
    events = dict(sse_events(response.text))
    assert events["error"]["error"] == kind
    assert events["error"]["message"].startswith("failed for https://")
    assert "hidden" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_failing_call_next_to_a_working_one(async_client, scripted, monkeypatch, streaming):
    fail_nominatim(monkeypatch, "connection_error")
    calls = [
        {"name": NOMINATIM, "args": {"query": "Berlin"}, "id": "g1"},
        {"name": "metadata_search", "args": {"query": "rivers"}, "id": "m1"},
    ]
    scripted.replies = [{"content": "", "tool_calls": calls}]

    messages, events = await chat_messages(async_client, streaming)

    assert len(scripted.inputs) == 2
    results = tool_results(scripted.inputs[1])
    assert results["g1"].status == "error"
    assert results["m1"].status == "success"
    assert sum(isinstance(m, ToolMessage) for m in scripted.inputs[1]) == 2
    assert visible_ai_text(messages)[-1] == "Finished"
    if streaming:
        # Each call ran once: the working call isn't repeated after the failure.
        assert sorted(d["tool"] for n, d in events if n == "tool_start") == sorted(
            c["name"] for c in calls
        )


def invalid_resume():
    from langgraph.errors import _mark_invalid_resume

    error = ValueError("resume value does not match the schema")
    _mark_invalid_resume(error)
    return error


@pytest.mark.parametrize(
    "error",
    [GraphInterrupt(), invalid_resume(), asyncio.CancelledError()],
    ids=["interrupt", "invalid_resume", "cancelled"],
)
@pytest.mark.asyncio
async def test_interrupts_and_cancellation_still_propagate(error):
    from services.agent_errors import ToolErrorMiddleware

    middleware = ToolErrorMiddleware()
    request = Mock(tool_call={"name": "t", "id": "1"}, state={})

    def handler(request):
        raise error

    async def ahandler(request):
        raise error

    with pytest.raises(type(error)):
        middleware.wrap_tool_call(request, handler)
    with pytest.raises(type(error)):
        await middleware.awrap_tool_call(request, ahandler)


def test_tool_error_text_is_short_and_drops_query_strings():
    from services.agent_errors import ERROR_DETAIL_LIMIT, tool_error_text

    assert tool_error_text(TimeoutError()) == "TimeoutError"
    assert tool_error_text(None) == "Error"
    assert (
        tool_error_text(RuntimeError("GET https://api.example.com/v1/geo?key=abc&q=x failed"))
        == "RuntimeError: GET https://api.example.com/v1/geo?… failed"
    )
    long = tool_error_text(ValueError("x" * 1000))
    assert long.startswith("ValueError: ") and long.endswith("…")
    assert len(long) == len("ValueError: ") + ERROR_DETAIL_LIMIT

    secrets = ["hunter2", "sk-live", "abc123", "abcdef0123", "zzz9", "s3cr3t", "sigval"]
    for secret_text, kept in [
        ("could not connect to postgresql://geo:hunter2@db:5432/gis", "postgresql://…@db"),
        ("401 for header Authorization: Bearer sk-live-abcdefgh123", "Authorization: "),
        ("upstream said api_key=abc123 is invalid", "api_key=…"),
        ("request failed: token: abcdef0123", "token: …"),
        ('400 for body {"api_key": "sk-live-1", "q": "x"}', '"api_key": …'),
        ("headers={'x-api-key': 'abc123', 'accept': 'json'}", "'x-api-key': …"),
        ("'password': 'hunter2 with spaces' rejected", "'password': …"),
        ('{"access_token":"abc123"}', '"access_token":…'),
        ("client_secret=s3cr3t refresh_token=zzz9 failed", "client_secret=… refresh_token=…"),
        ("Authorization: sk-live-0123 was refused", "Authorization: …"),
        ("Cookie: session=abc123; theme=dark", "Cookie: …"),
        ("signed with X-Amz-Signature=sigval", "X-Amz-Signature=…"),
        ("api_key = 'abc123 def' unknown", "api_key = …"),
        ("got 401 with Basic s3cr3t", "Basic …"),
    ]:
        text = tool_error_text(RuntimeError(secret_text))
        assert kept in text, text
        assert not any(s in text for s in secrets), text
    # A bare question mark is ordinary text, not a query string.
    assert tool_error_text(RuntimeError("Is /data/x ready? no")) == (
        "RuntimeError: Is /data/x ready? no"
    )


def test_tool_error_text_survives_hostile_exceptions():
    import time

    from services.agent_errors import tool_error_text

    class Unprintable(Exception):
        def __str__(self):
            raise ValueError("no text")

    assert tool_error_text(Unprintable()) == "Unprintable"
    started = time.perf_counter()
    tool_error_text(RuntimeError("/a" * 500_000))  # slashes without spaces: worst case
    tool_error_text(RuntimeError("a-" * 500_000))  # one long run of names to try
    assert time.perf_counter() - started < 1


@pytest.mark.asyncio
async def test_interrupted_tool_is_not_reported_as_failed(async_client, stream_agent):
    async def events(*args, **kwargs):
        yield {"event": "on_tool_start", "name": "ask_user", "run_id": "r1", "data": {}}
        yield {
            "event": "on_tool_error",
            "name": "ask_user",
            "run_id": "r1",
            "data": {"error": GraphInterrupt()},
        }
        yield end_event()

    stream_agent.astream_events = events
    response = await async_client.post("/api/chat/stream", json=payload())
    assert "event: tool_start" in response.text
    assert "event: tool_end" not in response.text
