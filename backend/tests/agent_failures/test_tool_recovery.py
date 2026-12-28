"""What the agent does around its tools. Each scenario also asks a follow-up question in
the same session and checks it gets its own answer. Every check runs on both /api/chat
and /api/chat/stream."""

import pytest
from agentprobe.sweep import sweep

from .client import QUESTION, ROUTES, chat_client


@pytest.mark.parametrize("route", ROUTES)
def test_the_agent_recovers_from_tool_problems(route):
    """A normal call to each tool, an empty result, a tool name the model invents and
    invalid arguments: each ends with an answer, and the conversation stays usable."""
    report = sweep(
        chat_client(route),
        QUESTION,
        include=["normal_call", "tool_empty", "unknown_tool", "invalid_args"],
    )
    report.assert_ok()


@pytest.mark.parametrize("route", ROUTES)
def test_a_failing_call_next_to_a_working_one(route):
    """The model asks for two calls at once and the first one raises: the agent must not
    run the successful call again, and the user still gets an answer."""
    report = sweep(chat_client(route), QUESTION, include=["batch"])
    report.assert_ok()
