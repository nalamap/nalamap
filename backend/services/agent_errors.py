"""Tool exceptions go back to the model as error results instead of ending the turn (#346)."""

import logging
import re

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphBubbleUp

logger = logging.getLogger(__name__)

ERROR_DETAIL_LIMIT = 300
# The tool progress panel shows the error under the tool name, so keep it short there.
UI_ERROR_DETAIL_LIMIT = 120
# Query strings can carry API keys or user input; keep the host and path only.
_URL_QUERY = re.compile(r"((?:https?://|/)[^\s?'\"<>]*)\?[^\s'\"<>)]*")


def session_id_of(state):
    """The chat session of an agent state, for log lines."""
    options = state.get("options") if isinstance(state, dict) else None
    if isinstance(options, dict):
        return options.get("session_id")
    return getattr(options, "session_id", None)


def tool_error_text(error, limit: int = ERROR_DETAIL_LIMIT) -> str:
    """Short description of a tool failure, safe to show the model and the user."""
    detail = "" if error is None else _URL_QUERY.sub(r"\1?…", str(error)).strip()
    if len(detail) > limit:
        detail = detail[: limit - 1] + "…"
    name = type(error).__name__ if isinstance(error, BaseException) else "Error"
    return f"{name}: {detail}" if detail else name


class ToolErrorMiddleware(AgentMiddleware):
    """Return a tool's exception to the model as an error ToolMessage.

    LangChain's ToolNode handles only invalid arguments by default and re-raises any
    other exception, which ends the agent run: /api/chat answers with a generic retry
    message and /api/chat/stream ends without a result. With an error result the model
    can explain the failure or try another tool, within the model-call budget, and in a
    parallel batch the other calls keep their results. Interrupts (GraphBubbleUp) and
    cancellation (a BaseException) still propagate.
    """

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
        except GraphBubbleUp:
            raise
        except Exception as error:
            return self._error_result(request, error)

    async def awrap_tool_call(self, request, handler):
        try:
            return await handler(request)
        except GraphBubbleUp:
            raise
        except Exception as error:
            return self._error_result(request, error)
