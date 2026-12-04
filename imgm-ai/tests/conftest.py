"""
Settings for the tests, read by pytest before any test file is imported.

Importing the agent builds its model clients and tools, which want a few settings.
The tests never call a model, a search or a database, so placeholders are enough,
and they make a run the same on the laptop as on GitHub's machines.
"""

import os

os.environ["LLM_PROVIDER"] = "ollama"  # builds a local client; nothing is sent
os.environ["TAVILY_API_KEY"] = "not-used-in-tests"  # Tavily's tool refuses to exist without one
os.environ["TYPESAFE_API_KEY"] = ""  # no Jev client
os.environ["LANGSMITH_TRACING"] = "false"  # no traces from test runs
