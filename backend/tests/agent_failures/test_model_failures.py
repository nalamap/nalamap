"""What the agent does when the model misbehaves: loops on tool calls, or replies with
nothing. Every check runs on both /api/chat and /api/chat/stream."""

import pytest
from agentprobe.sweep import sweep

from .client import QUESTION, ROUTES, chat_client


@pytest.mark.parametrize("route", ROUTES)
def test_a_model_stuck_calling_tools_is_stopped_at_the_call_budget(route):
    """#334: a model that keeps asking for a tool made about 5,000 model calls per
    message. The app must stop it within 25 calls and answer the user."""
    report = sweep(
        chat_client(route),
        QUESTION,
        include=["stuck"],
        max_model_calls=25,
        over_budget="fail",
    )
    report.assert_ok()


@pytest.mark.parametrize("route", ROUTES)
def test_an_empty_model_reply_still_gives_the_user_an_answer(route):
    report = sweep(chat_client(route), QUESTION, include=["empty_reply"])
    report.assert_ok()
