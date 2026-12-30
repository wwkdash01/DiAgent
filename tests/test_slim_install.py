"""Run inside the isolated Slim build. Each entry gets a fresh interpreter."""

import json
import os
import subprocess
import sys
import unittest

from test_entry_capabilities import install_spec


def cold_start(config, managed, checks):
    code = """
import json, sys
from importlib.util import find_spec
from app.entry_capabilities import check_installed
config = json.loads(sys.argv[1])
selected = check_installed(config, managed=json.loads(sys.argv[2]))
assert selected["adapter"]["harness"] == config["framework"]
assert "app.main" not in sys.modules and "app.task.runner" not in sys.modules
"""
    subprocess.run([sys.executable, "-B", "-c", code + checks, json.dumps(config), json.dumps(managed)],
                   check=True, timeout=60)


@unittest.skipUnless(os.getenv("DIAGENT_TEST_FRAMEWORK") == "pydantic-ai", "requires isolated Slim image")
class SlimInstall(unittest.TestCase):
    def test_slim_only(self):
        for selected in ("task", "service"):
            for managed in (False, True):
                with self.subTest(selected=selected, managed=managed):
                    config = install_spec("pydantic-ai", selected, "2.84.0", managed)
                    cold_start(config, managed, """
assert find_spec("deepagents") is None and find_spec("langchain") is None
assert "pydantic_ai.models.openai" in sys.modules
from app.core import RequestPreprocessor, ResponseFormatter
from app.task import TaskConfig
assert "app.task.triggers" not in sys.modules
assert "app.task.runner" not in sys.modules and "app.core.agent" not in sys.modules
""")


if __name__ == "__main__":
    unittest.main()
