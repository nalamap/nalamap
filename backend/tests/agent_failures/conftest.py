"""Offline agent failure tests with AgentProbe (optional).

They run only where agentprobe-toolkit is installed: the "Agent failure tests" CI job
installs it (see requirements.txt here). Anywhere else, including the main test job,
this folder isn't collected. No model or geocoding service is called: AgentProbe
answers every chat-model request itself and stubs the tools, so no API key is needed.
"""

import importlib.util

if importlib.util.find_spec("agentprobe") is None:
    collect_ignore_glob = ["test_*.py"]
