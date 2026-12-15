"""Offline Worker socket and model peers. Run in the isolated test container."""
import asyncio
import json
import os
import secrets
import sys
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from fixture import SCHEMA, anthropic, openai


QUOTES = "A: 12 元，B: 10 元，C: 11 元"
QUESTION = "请确认采购数量？"
ANSWER = "200 件"
SUMMARY = "选择 B，200 件 × 10 元 = 2000 元"
SOCKET = "/tmp/handoff.sock"


def returned(messages):
    """Read tool outputs as the receiving provider actually sees them."""
    values = {}
    for message in messages:
        if message["role"] == "tool":
            values[message["tool_call_id"]] = message["content"]
        elif message["role"] == "user" and isinstance(message["content"], list):
            for part in message["content"]:
                if part["type"] == "tool_result":
                    result = part["content"]
                    if isinstance(result, list):
                        result = "".join(p["text"] for p in result if p["type"] == "text")
                    values[part["tool_use_id"]] = result
    return values


class Scenario:
    def __init__(self):
        self.key = secrets.token_hex(20)
        self.context = None
        self.calls = {}
        self.model_inputs = []
        self.methods = []
        self.mode = "serial"

    async def model(self, request):
        assert request.headers.get("authorization") == "Bearer " + self.key
        body = await request.json()
        values = returned(body["messages"])
        tools = [tool.get("function", tool)["name"] for tool in body["tools"]]
        assert "ask_user" in tools
        self.model_inputs.append(values)
        is_openai = request.url.path.endswith("/chat/completions")
        build = openai if is_openai else anthropic
        calls = []
        if not values and self.mode != "empty":
            calls.append(("tool-a", {"query": "sample-1"}))
        if not values and self.mode == "parallel":
            calls.append(("tool-b", {"query": "sample-2"}))
        if "call-ask_user" not in values and (self.mode != "serial" or values):
            calls.append(("ask_user", {"question": QUESTION}))
        if not calls:
            assert values["call-ask_user"] == ANSWER, values
            if self.mode != "empty":
                assert values["call-tool-a"] == QUOTES
            if self.mode == "parallel":
                assert values["call-tool-b"] == "含税"
            response = build("demo", "", {}, False, "")
            answer = ANSWER if self.mode == "empty" else SUMMARY
            if is_openai:
                response["choices"][0]["message"]["content"] = answer
            else:
                response["content"][0]["text"] = answer
            return JSONResponse(response)
        responses = [build("demo", name, args, False, "") for name, args in calls]
        if is_openai:
            responses[0]["choices"][0]["message"]["tool_calls"] = [
                item["choices"][0]["message"]["tool_calls"][0] for item in responses]
        else:
            responses[0]["content"] = [item["content"][0] for item in responses]
        return JSONResponse(responses[0])

    async def worker(self, reader, writer):
        frame = json.loads(await reader.readline())
        method, params = frame["method"], frame["params"]
        self.methods.append(method)
        try:
            if method == "advance" and self.mode in ("parallel", "observe-failed"):
                name = params["invocation_id"]
                self.inflight.add(name)
                assert await asyncio.wait_for(reader.read(1), 5) == b""
                self.detached.add(name)
                return
            if method == "input.context" and self.mode == "expired":
                response = dict(ok=False, error="INPUT_NO_LONGER_VALID")
            else:
                response = dict(ok=True, value=self.handle(method, params))
            writer.write(json.dumps(response).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()

    def handle(self, method, params):
        if method == "ready":
            return params
        if method == "describe":
            return dict(external_input="1.0", input_observe=self.mode in ("parallel", "observe-failed"),
                        tools=[SCHEMA, SCHEMA | {"name": "tool-b"}])
        if method == "input.context":
            return self.context
        if method == "request":
            assert self.context is None and params["key"] not in self.calls
            self.calls[params["key"]] = params
            return dict(id=params["tool"], state="prepared")
        if method == "input.observe":
            name = params["invocation_id"]
            assert name in self.inflight
            return dict(id=name, state="failed" if self.mode == "observe-failed" else "dispatched")
        if method == "advance":
            name = params["invocation_id"]
            return dict(id=name, state="succeeded", result=self.result(name))
        if method == "input.ask":
            assert params["question"] == QUESTION and params["call_id"] == "call-ask_user"
            results = []
            for message in params["history"]:
                for call in message.get("tool_calls", []):
                    if call["name"] == "ask_user":
                        assert "key" not in call
                        results.append(dict(id=call["id"], answer=ANSWER))
                    else:
                        dispatched = self.calls[call["key"]]
                        assert (dispatched["tool"], dispatched["arguments"]) == (call["name"], call["arguments"])
                        results.append(dict(id=call["id"], invocation_id=call["name"], result=self.result(call["name"])))
            self.context = dict(version=1, run_id="run", question_id="q", call_id=params["call_id"],
                                history=params["history"], results=results[::-1])
            return dict(id="q", call_id=params["call_id"], state="registered", expires_at=4000000000)
        if method == "verify_required":
            expected = [{"tool": call["tool"], "arguments": call["arguments"]} for call in self.calls.values()]
            ordered = lambda items: sorted(json.dumps(item, sort_keys=True) for item in items)
            assert ordered(params["requirements"]) == ordered(expected)
            return dict(verified=True, required_tool_count=len(self.calls))
        raise AssertionError(method)

    @staticmethod
    def result(tool):
        return dict(content=[dict(type="text", text=QUOTES if tool == "tool-a" else "含税")], isError=False)

    async def attempt(self, provider, tools):
        base = "http://127.0.0.1:8080" + ("/v1" if provider == "openai" else "")
        Path("/opt/dios/agent.json").write_text(json.dumps(dict(provider=provider, model="demo",
                                                                base_url=base, tools=tools)))
        env = dict(os.environ, DIOS_RUN_ID="run", DIOS_TOOL_SOCKET=SOCKET,
                   DIOS_WORK_INPUT=json.dumps(dict(goal="比较报价", sample={"id": "sample-1"})))
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "dual_agent", "task",
                                                   stdout=asyncio.subprocess.PIPE, env=env)
        stdout, _ = await proc.communicate()
        frames = list(map(json.loads, stdout.splitlines()))
        assert frames[0]["type"] == "session" and self.key.encode() not in stdout
        return proc.returncode, frames

    async def exercise(self, mode, first, second):
        self.context, self.calls, self.model_inputs, self.methods = None, {}, [], []
        self.mode = mode
        self.inflight, self.detached = set(), set()
        tools = {"empty": [], "observe-failed": ["tool-a"], "serial": ["tool-a"], "parallel": ["tool-a", "tool-b"]}[mode]
        status, waiting = await self.attempt(first, tools)
        if mode in ("parallel", "observe-failed"):
            assert self.inflight == self.detached == set(tools)
            for method in ("request", "advance", "input.observe"):
                assert self.methods.count(method) == len(tools)
        if mode == "observe-failed":
            assert status and waiting[-1]["type"] == "error" and "input.ask" not in self.methods
            print(json.dumps(dict(fault=mode, methods=self.methods, frames=waiting)))
            return
        assert status == 0 and [f["type"] for f in waiting] == ["session", "usage"], waiting
        assert self.context and len(self.calls) == len(tools)
        status, finished = await self.attempt(second, tools)
        assert status == 0 and finished[-1]["type"] == "result", finished
        assert finished[-1]["result"]["summary"] == (ANSWER if not tools else SUMMARY)
        assert self.methods.count("request") == len(tools)
        print(json.dumps(dict(mode=mode, providers=[first, second], methods=self.methods,
                              model_inputs=self.model_inputs, waiting=waiting, finished=finished), ensure_ascii=False))
        if mode == "parallel":
            self.context["results"].pop()
            for fault in ("missing", "expired"):
                self.mode, self.methods, self.model_inputs = fault, [], []
                status, frames = await self.attempt(second, tools)
                assert status and frames[-1]["type"] == "error" and not self.model_inputs
                assert self.methods == ["ready", "describe", "input.context"]
                print(json.dumps(dict(fault=fault, methods=self.methods, frames=frames)))


async def main():
    scenario = Scenario()
    Path("/run/secrets/model_key").write_text(scenario.key)
    app = Starlette(routes=[Route(path, scenario.model, methods=["POST"])
                            for path in ("/v1/chat/completions", "/v1/messages")])
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8080, log_level="error"))
    async with await asyncio.start_unix_server(scenario.worker, SOCKET):
        running = asyncio.create_task(server.serve())
        try:
            while not server.started:
                await asyncio.sleep(.02)
            await scenario.exercise("serial", "openai", "openai")
            await scenario.exercise("parallel", "anthropic", "openai")
            await scenario.exercise("observe-failed", "openai", "openai")
            await scenario.exercise("empty", "openai", "anthropic")
        finally:
            server.should_exit = True
            await running


if __name__ == "__main__":
    asyncio.run(main())
