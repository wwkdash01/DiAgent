"""核心Agent逻辑"""

from .preprocessor import RequestPreprocessor
from .response_formatter import ResponseFormatter

__all__ = [
    "AgentService", 
    "get_agent_service",
    "RequestPreprocessor", 
    "ResponseFormatter"
]


def __getattr__(name):
    if name in ("AgentService", "get_agent_service"):
        from . import agent
        return getattr(agent, name)
    raise AttributeError(name)
