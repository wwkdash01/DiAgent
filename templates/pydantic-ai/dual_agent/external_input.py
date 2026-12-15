"""Translate Worker-owned input snapshots into provider-neutral Pydantic AI messages."""
from contextlib import nullcontext
from typing import Annotated, Any, Literal

from dios_sdk import WorkloadError, digest, encoded
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.messages import (
    ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)

from .tracing import operation

ASK = "ask_user"
Identifier = Annotated[str, Field(min_length=1, max_length=160)]
Answer = Annotated[str, Field(min_length=1, max_length=4000)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Call(Strict):
    id: Identifier
    name: Identifier
    arguments: dict[str, Any]
    key: Identifier | None = None


class Message(Strict):
    role: Literal["user", "assistant"]
    content: str
    tool_calls: list[Call] = Field(default_factory=list)


class Reply(Strict):
    id: Identifier
    answer: Answer


class Receipt(Strict):
    id: Identifier
    invocation_id: Identifier
    result: dict


class Snapshot(Strict):
    version: Literal[1]
    run_id: Identifier
    question_id: Identifier
    call_id: Identifier
    history: list[Message] = Field(min_length=2, max_length=128)
    results: list[Reply | Receipt] = Field(min_length=1, max_length=129)


def tool_text(result: dict) -> str:
    if not isinstance(result, dict) or result.get("isError", False) is not False:
        raise ValueError("tool failed")
    parts = result.get("content")
    if not isinstance(parts, list) or not parts or not all(
        isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str) for p in parts
    ):
        raise ValueError("expected a text tool receipt")
    return "\n".join(p["text"] for p in parts)


def question(arguments: dict) -> str:
    text = arguments.get("question")
    if set(arguments) != {"question"} or not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise ValueError("invalid question")
    return text


def restore(context, run_id, prompt, allowed):
    """Validate the complete snapshot before exposing any part to the model."""
    snap = Snapshot.model_validate(context)
    first = snap.history[0]
    if snap.run_id != run_id or first.role != "user" or first.content != prompt or first.tool_calls:
        raise ValueError("wrong task")
    results = {item.id: item for item in snap.results}
    if len(results) != len(snap.results) or not isinstance(results.get(snap.call_id), Reply):
        raise ValueError("ambiguous input")
    if snap.call_id not in {c.id for c in snap.history[-1].tool_calls}:
        raise ValueError("unmatched question")
    keys, invocations = set(), set()
    messages = [ModelRequest(parts=[UserPromptPart(prompt)])]
    for msg in snap.history[1:]:
        if msg.role != "assistant" or not msg.tool_calls:
            raise ValueError("unmatched response")
        parts = [TextPart(msg.content)] if msg.content else []
        returns = []
        for call in msg.tool_calls:
            item = results.pop(call.id, None)
            if call.name == ASK:
                question(call.arguments)
                if "key" in call.model_fields_set or not isinstance(item, Reply) or not item.answer.strip():
                    raise ValueError("missing answer")
                content = item.answer
            else:
                if (call.name not in allowed or not call.key or call.key in keys or
                        not isinstance(item, Receipt) or item.invocation_id in invocations):
                    raise ValueError("missing or ambiguous receipt")
                keys.add(call.key)
                invocations.add(item.invocation_id)
                content = tool_text(item.result)
            parts.append(ToolCallPart(call.name, call.arguments, call.id))
            returns.append(ToolReturnPart(call.name, content, call.id))
        messages.extend([ModelResponse(parts=parts), ModelRequest(parts=returns)])
    if results:
        raise ValueError("unexpected receipt")
    return messages


def available_tools(description, allowed):
    from pydantic_ai.tools import ToolDefinition
    from pydantic_ai.toolsets import ExternalToolset

    definitions = [ToolDefinition(
        name=ASK, description="Ask the user one question if essential information is missing.",
        parameters_json_schema={"type": "object", "properties": {"question": {"type": "string"}},
                                "required": ["question"], "additionalProperties": False},
    )]
    for tool in description["tools"]:
        if tool["name"] == ASK:
            raise ValueError("reserved external input tool")
        if tool["name"] in allowed:
            definitions.append(ToolDefinition(name=tool["name"], description=tool.get("description"),
                                              parameters_json_schema=tool["inputSchema"]))
    return ExternalToolset(definitions)


def preflight(params):
    """Check the exact SDK frame before starting any side effect in this batch."""
    history = params["history"]
    count = sum(len(message.get("tool_calls", [])) for message in history)
    frame = encoded({"method": "input.ask", "params": params}) + b"\n"
    if len(history) > 128 or count > 129 or len(frame) > 65536:
        raise ValueError("question history exceeds Worker limits")


async def observe_advance(channel, identifier):
    """Observe dispatch without waiting for its potentially long-running result."""
    import asyncio

    params = {"invocation_id": identifier}
    active = asyncio.create_task(channel.request("advance", params))
    try:
        while not active.done():
            done, _ = await asyncio.wait({active}, timeout=.2)
            if done:
                break
            status = await channel.request("input.observe", params)
            if status["id"] != identifier:
                raise ValueError("invocation changed")
            if status["state"] == "dispatched":
                return active.result() if active.done() else status
            if status["state"] == "denied":
                raise WorkloadError("TOOL_APPROVAL_DENIED")
            if status["state"] == "succeeded":
                return await active
            if status["state"] not in {"prepared", "awaiting_approval"} or status.get("expired"):
                raise ValueError("unresolved tool invocation")
        return active.result()
    finally:
        # The SDK owns only the client socket. The Worker owns the operation.
        active.cancel()
        await asyncio.gather(active, return_exceptions=True)


async def submit(channel, call, asking, *, observe=False):
    """Submit once. Advancing an invocation never creates a new submission key."""
    import asyncio

    item = await channel.request("request", {
        "tool": call.name, "arguments": call.arguments, "key": call.key,
    })
    identifier = item["id"]
    while True:
        if item["id"] != identifier:
            raise ValueError("invocation changed")
        state = item["state"]
        if state == "denied":
            raise WorkloadError("TOOL_APPROVAL_DENIED")
        if asking and state == "dispatched":
            return None
        if state == "succeeded" and "result" in item:
            return ToolReturnPart(call.name, tool_text(item["result"]), call.id)
        if state not in {"prepared", "awaiting_approval", "dispatched", "succeeded"} or (
            state in {"prepared", "awaiting_approval"} and item.get("expired")
        ):
            raise ValueError("unresolved tool invocation")
        # Time only waits with known pending approval. The next advance could
        # already execute the tool and must not inflate approval time.
        if asking and observe and state in {"prepared", "awaiting_approval"}:
            item = await observe_advance(channel, identifier)
            if item["state"] in {"prepared", "awaiting_approval"}:
                with operation("agent.approval_wait") if item["state"] == "awaiting_approval" else nullcontext():
                    await asyncio.sleep(.2)
        else:
            with operation("agent.approval_wait") if state == "awaiting_approval" else nullcontext():
                await asyncio.sleep(.5)
            item = await channel.request("advance", {"invocation_id": identifier})


async def run_task(agent, prompt, channel, allowed, description, run_id, usage, limits):
    """A registered question ends this attempt; only a later Worker can supply answers."""
    import asyncio

    from pydantic_ai import DeferredToolRequests

    tools = available_tools(description, allowed)
    visible = {t.name for t in tools.tool_defs}
    context = await channel.resume_context()
    if context is None:
        history = [{"role": "user", "content": prompt}]
        messages = []
    else:
        messages = restore(context, run_id, prompt, visible)
        history = list(context["history"])

    seen = {c["id"] for m in history for c in m.get("tool_calls", [])}
    submitted = {digest([c["name"], c["arguments"]]) for m in history
                 for c in m.get("tool_calls", []) if "key" in c}
    while True:
        result = await agent.run(None if messages else prompt, message_history=messages, usage=usage,
                                 usage_limits=limits, output_type=[str, DeferredToolRequests],
                                 toolsets=[tools])
        if not isinstance(result.output, DeferredToolRequests):
            return result

        messages = result.all_messages()
        calls = []
        ask = None
        for part in result.output.calls:
            call = Call(id=part.tool_call_id, name=part.tool_name, arguments=part.args_as_dict())
            if call.id in seen or call.name not in visible:
                raise ValueError("duplicate or unauthorized tool call")
            seen.add(call.id)
            if call.name == ASK:
                if ask is not None:
                    raise ValueError("only one outstanding question is allowed")
                question(call.arguments)
                ask = call
            else:
                fingerprint = digest([call.name, call.arguments])
                if fingerprint in submitted:
                    raise ValueError("cannot repeat a submitted tool operation")
                submitted.add(fingerprint)
                call.key = "tool:" + digest([run_id, call.id])
            calls.append(call)
        if not calls:
            raise ValueError("missing tool request")
        # Pydantic AI accounts for locally executed tools, not deferred calls.
        if usage.tool_calls + len(calls) > limits.tool_calls_limit:
            raise ValueError("tool budget exceeded")
        usage.tool_calls += len(calls)
        content = "".join(p.content for p in messages[-1].parts if isinstance(p, TextPart))
        history.append({"role": "assistant", "content": content,
                        "tool_calls": [c.model_dump(exclude_none=True) for c in calls]})

        if ask:
            params = dict(question=question(ask.arguments), call_id=ask.id, history=history)
            preflight(params)
        observe = description.get("input_observe") is True
        # Two submissions can hold two advances and two observations. Reserve
        # the other four Worker sockets for detached dispatch and control calls.
        slots = asyncio.Semaphore(2)

        async def limited_submit(call):
            async with slots:
                with operation("agent.tool", attributes={"agent.tool.kind": "worker"}):
                    return await submit(channel, call, ask is not None, observe=observe)

        async with asyncio.TaskGroup() as group:
            pending = [group.create_task(limited_submit(c))
                       for c in calls if c is not ask]
        if ask:
            registration = await channel.ask(**params)
            if (registration.get("state") != "registered" or registration.get("call_id") != ask.id
                    or not registration.get("id")):
                raise ValueError("question was not registered")
            return None
        messages.append(ModelRequest(parts=[task.result() for task in pending]))
