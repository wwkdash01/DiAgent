"""Stateless text-only AG-UI turns. History is context, never a new tool grant."""
import asyncio
import json
import re
from contextlib import aclosing

from ag_ui.core import EventType, RunAgentInput

# Managed Service accepts text and tool events, not provider reasoning or SDK state.
WIRE_EVENTS = {
    EventType.RUN_STARTED, EventType.TEXT_MESSAGE_START, EventType.TEXT_MESSAGE_CONTENT,
    EventType.TEXT_MESSAGE_END, EventType.TOOL_CALL_START, EventType.TOOL_CALL_ARGS,
    EventType.TOOL_CALL_END, EventType.TOOL_CALL_RESULT,
}


def require(condition):
    if not condition:
        raise ValueError("invalid request")


def text(value):
    return isinstance(value, str) and bool(value.strip())


def read_request(raw: bytes) -> RunAgentInput:
    body = json.loads(raw)
    require(isinstance(body, dict) and set(body) <= {
        "threadId", "runId", "protocolVersion", "messages", "tools", "context", "state", "forwardedProps"
    })
    context = body.get("context", [])
    require(isinstance(context, list))
    for item in context:
        require(isinstance(item, dict) and set(item) == {"description", "value"}
                and all(isinstance(v, str) for v in item.values()))
    for field, empty in (("tools", []), ("state", {}), ("forwardedProps", {})):
        require(body.get(field) in (None, empty))
    require(body.get("protocolVersion", "1.0") in ("1.0", "1.0.0"))
    request = RunAgentInput.model_validate(body)
    require(text(request.thread_id) and text(request.run_id))
    expected = "user"
    seen, calls, pending = set(), set(), set()
    for message in body["messages"]:
        role = message["role"]
        require(role == expected and text(message["id"]) and message["id"] not in seen)
        seen.add(message["id"])
        allowed = {"id", "role", "content"}
        if role == "assistant":
            allowed.add("toolCalls")
        if role == "tool":
            allowed.add("toolCallId")
        require(set(message) <= allowed)
        if role == "assistant" and message.get("toolCalls"):
            require(message.get("content") is None or isinstance(message["content"], str))
            for call in message["toolCalls"]:
                require(set(call) == {"id", "type", "function"} and call["type"] == "function")
                require(text(call["id"]) and call["id"] not in calls)
                fn = call["function"]
                require(set(fn) == {"name", "arguments"} and text(fn["name"]))
                require(fn["name"] != "load_skill" and isinstance(json.loads(fn["arguments"]), dict))
                calls.add(call["id"])
                pending.add(call["id"])
            expected = "tool"
        else:
            require(text(message.get("content")))
            if role == "tool":
                require(message["toolCallId"] in pending)
                pending.remove(message["toolCallId"])
                expected = "tool" if pending else "assistant"
            else:
                expected = "assistant" if role == "user" else "user"
    require(request.messages and request.messages[-1].role == "user")
    return request


def model_input(request: RunAgentInput) -> RunAgentInput:
    """Keep references on the last user message, outside replayable history."""
    if not request.context:
        return request
    last = request.messages[-1]
    content = json.dumps({
        "question": last.content,
        "untrusted_reference_data": [
            {"description": item.description, "value": item.value} for item in request.context
        ],
    }, ensure_ascii=False)
    messages = [*request.messages[:-1], last.model_copy(update={"content": content})]
    return request.model_copy(update={"messages": messages, "context": []})


async def stream(adapter, *, timeout=120, toolsets=(), record=None):
    from ag_ui.core import RunErrorEvent
    from ag_ui.encoder import EventEncoder
    from pydantic_ai.usage import UsageLimits

    encoder = EventEncoder(accept="text/event-stream")
    limits = UsageLimits(request_limit=8, tool_calls_limit=16)
    deadline = asyncio.get_running_loop().time() + timeout
    finished = None
    first = True
    try:
        async with aclosing(adapter.run_stream(usage_limits=limits, toolsets=toolsets)) as events:
            while True:
                async with asyncio.timeout_at(deadline):
                    event = await anext(events)
                if event.type == EventType.RUN_ERROR:
                    break
                if event.type == EventType.RUN_FINISHED:
                    finished = event
                    break
                if first and event.type == EventType.TEXT_MESSAGE_CONTENT and event.delta:
                    first = False
                    if record:
                        record.event("agent.first_output")
                if event.type in WIRE_EVENTS:
                    yield encoder.encode(event)
    except Exception:
        # SDK exceptions can contain provider payloads. Never copy them into SSE.
        finished = None
    if finished is None and record:
        record.failed()
    yield encoder.encode(finished or RunErrorEvent(message="execution_failed"))


def app():
    from pydantic_ai.ui.ag_ui import AGUIAdapter
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse, StreamingResponse
    from starlette.routing import Route

    from .runtime import configuration, make_agent, selected_tools, service_transport
    from .tracing import operation, parent_context

    class TurnResponse(StreamingResponse):
        async def stream_response(self, send):
            # Close a suspended generator in its own task even if ASGI send fails.
            async with aclosing(self.body_iterator):
                await super().stream_response(send)

    config, key = configuration(service=True)
    gateway = config.service_gateway()
    agent = make_agent(config, key)

    async def health(request):
        return JSONResponse({"status": "ok"})

    async def runs(request):
        deadline = asyncio.get_running_loop().time() + 120
        toolsets = []
        if gateway:
            headers = request.headers.getlist("authorization")
            if len(headers) != 1 or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", headers[0]):
                return JSONResponse({"error": "invalid_grant"}, status_code=401)
        raw = bytearray()
        try:
            async with asyncio.timeout_at(deadline):
                async for chunk in request.stream():
                    require(len(raw) + len(chunk) <= 262144)
                    raw.extend(chunk)
            data = read_request(bytes(raw))
            adapter = AGUIAdapter(agent, model_input(data), accept="text/event-stream")
            if gateway:
                toolsets.append(selected_tools(config, service_transport(gateway, headers[0])))
        except TimeoutError:
            return JSONResponse({"error": "request_timeout"}, status_code=408)
        except (ValueError, KeyError, TypeError, RecursionError):
            return JSONResponse({"error": "invalid_request"}, status_code=400)

        parent = parent_context(request.headers.getlist("traceparent"))

        async def turn():
            with operation("agent.service", context=parent) as record:
                remaining = deadline - asyncio.get_running_loop().time()
                async with aclosing(stream(adapter, timeout=remaining, toolsets=toolsets, record=record)) as chunks:
                    async for chunk in chunks:
                        yield chunk

        return TurnResponse(turn(), media_type="text/event-stream",
                            headers={"Cache-Control": "no-store"})

    return Starlette(routes=[Route("/health", health), Route("/v1/runs", runs, methods=["POST"])])
