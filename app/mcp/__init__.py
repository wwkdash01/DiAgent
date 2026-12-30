"""MCP客户端模块"""

__all__ = ["MCPClientManager", "ToolRegistry"]


def __getattr__(name):
    if name in ("MCPClientManager",):
        from . import client
        return getattr(client, name)
    if name in ("ToolRegistry",):
        from . import tool_registry
        return getattr(tool_registry, name)
    raise AttributeError(name)
