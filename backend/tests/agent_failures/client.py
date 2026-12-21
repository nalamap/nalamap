"""The chat routes as the failure tests call them: chat(question, session_id) returns
the reply the user sees. Requests go through the app's own ASGI routes, as the project's
tests do; no model or geocoding service is called."""

import json
import os

import httpx

# The provider classes want a key at construction; the sweep intercepts them, so it's
# never used.
os.environ.setdefault("OPENAI_API_KEY", "sk-agentprobe-dummy")

from main import app  # noqa: E402

QUESTION = "Find the rivers in Berlin and show them on the map."
ROUTES = ["chat", "stream"]


def _payload(question: str, session_id: str, history: list) -> dict:
    return {
        "messages": list(history),
        "query": question,
        "geodata_last_results": [],
        "geodata_layers": [],
        "options": {
            "session_id": session_id,
            "geoserver_backends": [],
            "model_settings": {
                "model_provider": "openai",
                "model_name": "gpt-4o-mini",
                "max_tokens": 1000,
                "system_prompt": "You are a helpful assistant.",
            },
            "tools": [],
        },
    }


def _last_ai(messages: list) -> str:
    for message in reversed(messages):
        if message.get("type") == "ai":
            content = message.get("content")
            return content if isinstance(content, str) else ""
    return ""


def chat_client(route: str):
    """The app's entry point for the sweep: chat(question, session_id) -> the reply
    the user sees. A non-200 response or an SSE error event counts as a failure."""
    history: dict[str, list] = {}

    async def chat(question: str, session_id: str) -> str:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=120
        ) as client:
            body = _payload(question, session_id, history.get(session_id, []))
            if route == "chat":
                resp = await client.post("/api/chat", json=body)
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                messages = resp.json().get("messages") or []
            else:
                resp = await client.post(
                    "/api/chat/stream", json=body, headers={"Accept": "text/event-stream"}
                )
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                messages = []
                for block in resp.text.split("\n\n"):
                    lines = block.splitlines()
                    event = next((ln[7:] for ln in lines if ln.startswith("event: ")), None)
                    data = "".join(ln[6:] for ln in lines if ln.startswith("data: "))
                    if event == "error":
                        raise RuntimeError(f"SSE error event: {data[:200]}")
                    if event == "result":
                        messages = json.loads(data).get("messages") or []
        history[session_id] = messages
        return _last_ai(messages)

    return chat
