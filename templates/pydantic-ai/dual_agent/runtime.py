"""Only platform-mounted files select models, tools, and skills."""
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["openai", "anthropic"]
    model: str = Field(min_length=1, max_length=128)
    base_url: HttpUrl
    tool_gateway: HttpUrl | None = None
    tool_limit: int = Field(default=64, strict=True, ge=1, le=64)
    tools: list[Annotated[str, Field(pattern=r"^[\w.-]{1,64}$")]] = Field(default_factory=list, max_length=64)
    skills: list[Annotated[str, Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=64)]] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def validate_catalog(self):
        if len(self.tools) > self.tool_limit:
            raise ValueError("tool catalog exceeds the deployment limit")
        return self

    def service_gateway(self) -> str | None:
        if not self.tools:
            return None
        if self.tool_gateway is None or self.tool_gateway.path != "/v1/service-tools/mcp":
            raise ValueError("service tools require a managed gateway")
        return str(self.tool_gateway)

    @field_validator("base_url", "tool_gateway")
    @classmethod
    def no_embedded_credentials(cls, url):
        if url and (url.username or url.password or url.query or url.fragment):
            raise ValueError("credentials and query parameters are not allowed in endpoints")
        return url

    @field_validator("tools", "skills")
    @classmethod
    def distinct(cls, names):
        reserved = {"load_skill", "dios_task_submit", "dios_task_get", "dios_task_list"}
        if len(set(names)) != len(names) or reserved.intersection(names):
            raise ValueError("duplicate or reserved name")
        return names


def skills(root: Path, selected: list[str]):
    descriptions = {}
    paths = {}
    for name in selected:
        path = root / name / "SKILL.md"
        if path.resolve() != root.resolve() / name / "SKILL.md" or path.stat().st_size > 65536:
            raise ValueError("invalid skill path")
        with path.open(encoding="utf-8") as source:
            if source.readline().strip() != "---":
                raise ValueError("missing skill metadata")
            lines = []
            for line in source:
                if line.strip() == "---":
                    break
                lines.append(line)
            else:
                raise ValueError("incomplete skill metadata")
            meta = yaml.safe_load("".join(lines))
            if meta["name"] != name or not isinstance(meta["description"], str) or not meta["description"].strip():
                raise ValueError("invalid skill metadata")
            descriptions[name] = meta["description"]
            paths[name] = (path, len(lines) + 2)

    def load_skill(name: str) -> str:
        """Read the selected skill instructions when needed."""
        if name not in paths:
            raise ValueError("skill not granted")
        path, offset = paths[name]
        return "\n".join(path.read_text(encoding="utf-8").splitlines()[offset:]).strip()

    return "\n".join(f"{k}: {v}" for k, v in descriptions.items()), load_skill


def configuration(*, service=False):
    config = Config.model_validate_json(Path("/opt/dios/agent.json").read_bytes())
    if not service and len(config.tools) > 16:
        raise ValueError("Worker tool channel supports at most 16 tools")
    key = Path("/run/secrets/model_key").read_text().strip()
    if not key:
        raise ValueError("missing model credential")
    return config, key


def service_transport(gateway: str, authorization: str):
    """Attach the opaque grant only to requests for this exact platform route."""
    import httpx2
    from fastmcp.client.transports import StreamableHttpTransport

    endpoint = httpx2.URL(gateway)

    async def authorize(request):
        if request.url != endpoint:
            raise ValueError("unexpected gateway destination")
        request.headers["Authorization"] = authorization

    def client(**options):
        # MCP can follow same-origin redirects independently of the HTTP client.
        return httpx2.AsyncClient(timeout=options.get("timeout", 30), trust_env=False,
                                  follow_redirects=False, event_hooks={"request": [authorize]})

    return StreamableHttpTransport(gateway, httpx_client_factory=client)


def selected_tools(config: Config, transport):
    from pydantic_ai.mcp import MCPToolset

    mcp = MCPToolset(transport, tool_error_behavior="error", prefer_tasks=False)
    return mcp.filtered(lambda ctx, tool: tool.name in config.tools)


def make_agent(config: Config, key: str, transport=None):
    from pydantic_ai import Agent, Tool
    from .tracing import capability

    options = dict(base_url=str(config.base_url), api_key=key)
    if config.provider == "openai":
        from pydantic_ai.models.openai import OpenAIChatModel
        from pydantic_ai.providers.openai import OpenAIProvider
        model = OpenAIChatModel(config.model, provider=OpenAIProvider(**options))
    else:
        from pydantic_ai.models.anthropic import AnthropicModel
        from pydantic_ai.providers.anthropic import AnthropicProvider
        model = AnthropicModel(config.model, provider=AnthropicProvider(**options))
    # Task owns a process-scoped transport. Service supplies its tools only to run_stream.
    toolsets = [selected_tools(config, transport)] if transport is not None else []
    instructions = "Answer the user's request using only available tools."
    catalog, load = skills(Path("/opt/dios/skills"), config.skills)
    if catalog:
        instructions += "\nUse load_skill when relevant:\n" + catalog
    return Agent(model, instructions=instructions, tools=[Tool(load, ui_visibility="private")] if catalog else [],
                 toolsets=toolsets, retries=0, capabilities=[capability(config.provider)])
