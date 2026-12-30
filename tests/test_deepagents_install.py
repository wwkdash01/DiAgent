"""Validate a locked DeepAgents image without starting a provider or a worker."""

import os
import unittest

from test_entry_capabilities import install_spec
from test_slim_install import cold_start


@unittest.skipUnless(os.getenv("DIAGENT_TEST_FRAMEWORK") == "deepagents", "requires isolated DeepAgents image")
class DeepAgentsInstall(unittest.TestCase):
    def test_deepagents_only(self):
        for selected in ("task", "service"):
            for managed in (False, True):
                with self.subTest(selected=selected, managed=managed):
                    config = install_spec("deepagents", selected, "0.7.58", managed)
                    if managed:
                        config["entries"][selected]["requires"] = ["isolated-context"]
                    cold_start(config, managed, """
import os
from app.entry_capabilities import check_manual_entry
assert find_spec("pydantic_ai") is None
assert "deepagents" in sys.modules
os.environ["DIAGENT_DEPLOYMENT"] = json.dumps(config)
if config["entries"][config["entry"]]["requires"]:
    try:
        check_manual_entry(config["entry"])
    except ValueError as error:
        assert "Unsupported manual" in str(error)
    else:
        raise AssertionError("managed requirements accepted by manual entry")
elif config["entry"] == "task":
    from app.task import TaskRunner, run_task, run_scheduled
    from app.task.entrypoint import main
    assert "app.main" not in sys.modules
else:
    from app.main import app
    from app.core import AgentService
    assert "app.task.runner" not in sys.modules
from app.llm import BaseLLMAdapter, LLMFactory, get_llm
from app.mcp import MCPClientManager, ToolRegistry
""")


if __name__ == "__main__":
    unittest.main()
