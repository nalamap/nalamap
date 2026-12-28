"""Tool exceptions go back to the model as error results instead of ending the turn (#346)."""

import logging
import re

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphBubbleUp

try:
    from langgraph.errors import is_invalid_resume
except ImportError:  # older langgraph never marks resume errors

    def is_invalid_resume(error: BaseException) -> bool:
        return False


logger = logging.getLogger(__name__)

ERROR_DETAIL_LIMIT = 300
# The tool progress panel shows the error under the tool name, so keep it short there.
UI_ERROR_DETAIL_LIMIT = 120
# Only this much of an exception's text is redacted and kept; it also bounds regex cost.
_SCAN_LIMIT = 4 * ERROR_DETAIL_LIMIT
# Names whose value is a credential, with any prefix: api_key, x-api-key, client_secret,
# refresh_token, X-Amz-Signature, Authorization and Cookie headers.
_SECRET_NAME = (
    r"[\w-]{0,32}(?:key|token|secret|password|passwd|pwd|signature|credentials?|cookie"
    r"|authorization)"
)
# Credentials and query strings (which can carry API keys or user input) are dropped.
_REDACTIONS = [
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^\s/@'\"]+@", re.I), r"\1…@"),
    (re.compile(r"\b(bearer|basic)(\s+)[A-Za-z0-9._~+/=-]+", re.I), r"\1\2…"),
    (re.compile(r"\b(token)(\s+)[A-Za-z0-9._~+/=-]{8,}", re.I), r"\1\2…"),
    (
        # name=value, name: value, "name": "value" and 'name': 'a quoted value'
        re.compile(
            r"\b(" + _SECRET_NAME + r")(['\"]?\s*[=:]\s*)"
            r"(?:\"[^\"]*\"?|'[^']*'?|[^\s&'\",;)}\]]+)",
            re.I,
        ),
        r"\1\2…",
    ),
    (re.compile(r"((?:https?://|/)[^\s?'\"<>]*)\?[^\s'\"<>)]+"), r"\1?…"),
]


def session_id_of(state):
    """The chat session of an agent state, for log lines."""
    options = state.get("options") if isinstance(state, dict) else None
    if isinstance(options, dict):
        return options.get("session_id")
    return getattr(options, "session_id", None)


def error_detail(error, limit: int = ERROR_DETAIL_LIMIT) -> str:
    """An error's own text without credentials and query strings; empty if it has none."""
    try:
        detail = "" if error is None else str(error)[:_SCAN_LIMIT]
    except Exception:  # an exception whose __str__ fails still gets reported
        detail = ""
    for pattern, replacement in _REDACTIONS:
        detail = pattern.sub(replacement, detail)
    detail = detail.strip()
    if len(detail) > limit:
        detail = detail[: limit - 1] + "…"
    return detail


def tool_error_text(error, limit: int = ERROR_DETAIL_LIMIT) -> str:
    """Short description of a tool failure, safe to show the model and the user."""
    name = type(error).__name__ if isinstance(error, BaseException) else "Error"
    detail = error_detail(error, limit)
    return f"{name}: {detail}" if detail else name


class ToolErrorMiddleware(AgentMiddleware):
    """Return a tool's exception to the model as an error ToolMessage.

    LangChain's ToolNode handles only invalid arguments by default and re-raises any
    other exception, which ends the agent run: /api/chat answers with a generic retry
    message and /api/chat/stream ends without a result. With an error result the model
    can explain the failure or try another tool, within the model-call budget, and in a
    parallel batch the other calls keep their results. Interrupts (GraphBubbleUp),
    invalid interrupt resumes (as in ToolNode) and cancellation (a BaseException) still
    propagate.
    """

    @staticmethod
    def _propagates(error: Exception) -> bool:
        return isinstance(error, GraphBubbleUp) or is_invalid_resume(error)

    def _error_result(self, request, error: Exception) -> ToolMessage:
        call = request.tool_call
        logger.warning(
            "Tool %s failed (session: %s); returning the error to the model",
            call.get("name"),
            session_id_of(request.state),
            exc_info=error,
        )
        return ToolMessage(
            content=(
                f"Error: the tool {call.get('name')} failed and returned no result "
                f"({tool_error_text(error)}). Tell the user what failed, or try another "
                "tool if one fits."
            ),
            name=call.get("name"),
            tool_call_id=call["id"],
            status="error",
        )

    def wrap_tool_call(self, request, handler):
        try:
            return handler(request)
        except Exception as error:
            if self._propagates(error):
                raise
            return self._error_result(request, error)

    async def awrap_tool_call(self, request, handler):
        try:
            return await handler(request)
        except Exception as error:
            if self._propagates(error):
                raise
            return self._error_result(request, error)
