"""Optional in-process SDK verification. Only synthetic loopback peers are used."""
import asyncio
import io
import json
import os
import secrets
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import uvicorn
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.applications import Starlette
from starlette.routing import Route

import fixture
from dual_agent import runtime, service, task
from dual_agent.tracing import AgentProvider
from test_tracing import PARENT

EMAIL = "synthetic@example.invalid"
OPAQUE = secrets.token_urlsafe(32)


async def worker(reader, writer):
    try:
        frame = json.loads(await reader.readline())
        values = {"ready": frame["params"], "describe": dict(tools=[fixture.SCHEMA], external_input="1.0"),
                  "input.context": None, "request": dict(id="i", state="awaiting_approval"),
                  "advance": dict(id="i", state="succeeded", result=fixture.RESULT),
                  "verify_required": dict(verified=True, required_tool_count=1)}
        writer.write(json.dumps(dict(ok=True, value=values[frame["method"]])).encode() + b"\n")
        await writer.drain()
    finally:
        writer.close()


async def run_task(socket):
    env = dict(DIOS_WORK_INPUT=json.dumps({"prompt": "private-prompt"}), DIOS_TOOL_SOCKET=socket,
               DIOS_RUN_ID="worker-run", DIOS_ATTEMPT_ID="attempt")
    with patch.dict(os.environ, env), redirect_stdout(io.TextIOWrapper(io.BytesIO())) as out:
        status = await task.main()
        frames = list(map(json.loads, out.buffer.getvalue().splitlines()))
    assert status == 0 and frames[-1]["type"] == "result", frames[-1]["type"]
    assert "trace" not in str(frames)
    return frames[0]["session_id"]


async def run_service(mode, grant):
    prompt = {"failed": "provider-error", "cancelled": "stop-now sample-1: OK"}.get(mode, "private-prompt")
    body = dict(threadId=EMAIL, runId=OPAQUE, messages=[dict(id="m", role="user", content=prompt)])
    body["context"] = [dict(description="private-reference", value="private-object")]
    headers = {"authorization": "Bearer " + grant, "traceparent": PARENT,
               "tracestate": "test=private-state", "baggage": "test=private-baggage"}
    scope = dict(type="http", method="POST", path="/v1/runs", asgi={"spec_version": "2.3"},
                 headers=[(k.encode(), v.encode()) for k, v in headers.items()])
    sent = []
    disconnect = asyncio.Event()

    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return dict(type="http.request", body=json.dumps(body).encode())
        await disconnect.wait()
        return dict(type="http.disconnect")

    async def send(message):
        sent.append(message)
        if mode == "cancelled" and b"TEXT_MESSAGE_CONTENT" in message.get("body", b""):
            disconnect.set()

    async with asyncio.timeout(12):
        await service.app()(scope, receive, send)
    chunks = b"".join(m.get("body", b"") for m in sent)
    assert b"traceparent" not in chunks
    if mode == "ok":
        assert b"RUN_FINISHED" in chunks
    elif mode in ("failed", "denied"):
        assert b"RUN_ERROR" in chunks
    else:
        assert disconnect.is_set() and b"RUN_FINISHED" not in chunks


def verify(exporter, provider, mode, session):
    spans = exporter.get_finished_spans()
    by_name = {s.name: s for s in spans}
    root = by_name["agent.task" if session else "agent.service"]
    if session:
        assert root.attributes["dios.session_id"] == session
        assert root.attributes["dios.run_id"] == "worker-run"
        assert root.attributes["dios.attempt_id"] == "attempt"
        assert by_name["agent.approval_wait"].parent.span_id == by_name["agent.tool"].context.span_id
    else:
        assert root.parent.is_remote and root.parent.span_id == int("2" * 16, 16)
        assert root.context.trace_id == int("1" * 32, 16) and not root.context.trace_state
        assert not {"dios.run_id", "dios.thread_id"}.intersection(root.attributes)
    assert "agent.model" in by_name
    if mode == "ok":
        assert "agent.tool" in by_name
    for s in spans:
        assert s.instrumentation_scope.name == "dual_agent"
        if s.name in {"agent.model", "agent.tool"}:
            assert s.parent.span_id == root.context.span_id
        assert s.context.trace_id == root.context.trace_id
        assert not s.status.description
        assert not any(e.name == "exception" for e in s.events)
    events = [e.name for e in root.events]
    if mode in ("failed", "denied"):
        assert root.status.status_code == trace.StatusCode.ERROR and "agent.failed" in events
    else:
        assert events.count("agent.first_output") == 1
    if mode == "cancelled":
        assert "agent.cancelled" in events
    data = "".join(s.to_json() for s in spans)
    for marker in (EMAIL, OPAQUE, os.environ["FIXTURE_KEY"], *fixture.GRANTS.values(), "private-", "stop-now",
                   "provider-error", "upstream-private-detail", "sample-1", "Checked", "demo-model"):
        assert marker not in data
    print(json.dumps(dict(provider=provider, mode=mode, spans=[s.name for s in spans], events=events)))
    exporter.clear()


async def main():
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(AgentProvider(provider))
    key = os.environ["FIXTURE_KEY"] = secrets.token_hex(20)
    grant = fixture.GRANTS["probe:tools"] = secrets.token_urlsafe(32)
    denied = fixture.GRANTS["probe:denied"] = secrets.token_urlsafe(32)
    routes = [Route(path, fixture.model, methods=["POST"]) for path in ("/v1/chat/completions", "/v1/messages")]
    routes.append(Route("/v1/service-tools/mcp", fixture.mcp, methods=["POST"]))
    server = uvicorn.Server(uvicorn.Config(Starlette(routes=routes), host="127.0.0.1", port=8080, log_level="error"))
    with tempfile.TemporaryDirectory() as directory:
        socket = str(Path(directory) / "worker.sock")
        async with await asyncio.start_unix_server(worker, socket):
            running = asyncio.create_task(server.serve())
            try:
                while not server.started:
                    await asyncio.sleep(.02)
                for name in ("openai", "anthropic"):
                    base = "http://127.0.0.1:8080"
                    config = runtime.Config(provider=name, model="demo-model", tools=["tool-a"],
                                            base_url=base + ("/v1" if name == "openai" else ""),
                                            tool_gateway=base + "/v1/service-tools/mcp")
                    with patch.object(runtime, "configuration", return_value=(config, key)):
                        verify(exporter, name, "ok", await run_task(socket))
                        for mode in ("ok", "failed", "denied", "cancelled"):
                            await run_service(mode, denied if mode == "denied" else grant)
                            verify(exporter, name, mode, None)
            finally:
                server.should_exit = True
                await running


if __name__ == "__main__":
    asyncio.run(main())
