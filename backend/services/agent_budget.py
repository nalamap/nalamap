"""One model-call budget per chat request, including streamed plan continuations."""

import logging
from dataclasses import dataclass

from langchain.agents.middleware import ModelCallLimitMiddleware, hook_config
from langchain_core.messages import AIMessage

logger = logging.getLogger(__name__)

MAX_MODEL_CALLS = 25
# Allow room for before_model, model, after_model and tools in every round.
GRAPH_RECURSION_LIMIT = 6 * MAX_MODEL_CALLS
LIMIT_MESSAGE = (
    "I reached the processing limit before finishing your request. "
    "Please narrow your query or split it into smaller tasks."
)


@dataclass
class AgentBudget:
    """Shared only by invocations of a single streaming request."""

    calls: int = 0
    stopped: bool = False


class AgentCallLimit(ModelCallLimitMiddleware):
    """Use LangChain's per-run counter unless a stream shares a request budget."""

    def __init__(self):
        super().__init__(run_limit=MAX_MODEL_CALLS, exit_behavior="end")

    @hook_config(can_jump_to=["end"])
    def before_model(self, state, runtime):
        # LangChain's abefore_model also delegates to this hook.
        budget = runtime.context
        if isinstance(budget, AgentBudget):
            state = {**state, "run_model_call_count": budget.calls}
        stop = super().before_model(state, runtime)
        if stop:
            if isinstance(budget, AgentBudget):
                budget.stopped = True
            logger.warning("Agent model call limit reached (%d)", self.run_limit)
            return {**stop, "messages": [AIMessage(content=LIMIT_MESSAGE)]}
        if isinstance(budget, AgentBudget):
            budget.calls += 1
        return None
