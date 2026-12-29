"""Validate each async Chat Completions step before SDK choice folding."""
import json

import httpx
from langchain_openai import ChatOpenAI


def require(condition):
    if not condition:
        raise ValueError("Invalid single-choice completion")


def strict_json(raw):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs))
        return obj

    return json.loads(raw, object_pairs_hook=unique, parse_constant=lambda _: require(False))


class Step:
    def __init__(self, request):
        self.tools = bool(request.get("tools"))
        self.args = {}
        self.ids = set()
        self.text = False

    def accept(self, payload, streaming):
        require("error" not in payload and isinstance(payload["choices"], list))
        choice, = payload["choices"]
        index = choice.get("index", 0)
        require(type(index) is int and index == 0)
        require(("message" if streaming else "delta") not in choice)
        msg = choice["delta" if streaming else "message"]
        require(msg.get("role", "assistant" if streaming else None) == "assistant")
        require(not msg.get("refusal") and not msg.get("function_call"))
        if msg.get("content") is not None:
            self.text |= bool(msg["content"].strip())
        calls = msg.get("tool_calls") or []
        require(isinstance(calls, list))
        for pos, call in enumerate(calls):
            key = call["index"] if streaming else pos
            require(self.tools and type(key) is int and key >= 0)
            fn = call["function"]
            if key not in self.args:
                require(call["type"] == "function" and fn["name"].strip())
                require(call["id"].strip() and call["id"] not in self.ids)
                self.ids.add(call["id"])
                self.args[key] = []
            else:
                require(not call.get("id") and not fn.get("name"))
            self.args[key].append(fn.get("arguments", ""))
        finish = choice.get("finish_reason")
        if streaming and finish is None:
            return False
        if self.args:
            require(finish == "tool_calls")
            for parts in self.args.values():
                require(isinstance(strict_json("".join(parts)), dict))
        else:
            require(self.text and finish == "stop")
        return True


async def events(source):
    # Check complete UTF-8 lines and require an actual blank event delimiter.
    pending = b""
    data = []
    async for block in source.aiter_bytes():
        *lines, pending = (pending + block).split(b"\n")
        for line in lines:
            line = line.removesuffix(b"\r")
            if line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" ").decode())
            elif not line and data:
                yield "\n".join(data)
                data.clear()
            else:
                require(not line or line.startswith(b":"))
    require(not pending and not data)


class CheckedStream(httpx.AsyncByteStream):
    def __init__(self, source, step, usage):
        self.source = source
        self.step = step
        self.usage = usage

    async def aclose(self):
        await self.source.aclose()

    async def __aiter__(self):
        tail = []
        done = False
        async for data in events(self.source):
            require(not done)
            if data == "[DONE]":
                done = True
                continue
            payload = strict_json(data)
            event = b"data: " + json.dumps(payload).encode() + b"\n\n"
            if tail:
                require(self.usage and len(tail) == 1 and payload["choices"] == [])
                require(isinstance(payload["usage"], dict) and payload["usage"])
                require(payload.keys() <= {"id", "object", "model", "created", "choices", "usage",
                                           "service_tier", "system_fingerprint"})
                tail.append(event)
            elif self.step.accept(payload, streaming=True):
                tail.append(event)
            else:
                yield event
        require(done and tail)
        yield b"".join(tail) + b"data: [DONE]\n\n"


class CheckedClient(httpx.AsyncClient):
    async def send(self, request, **kwargs):
        require(request.url.path.endswith("/chat/completions"))
        body = strict_json(request.content)
        n = body.get("n", 1)
        require(type(n) is int and n == 1)
        response = await super().send(request, **kwargs)
        if not response.is_success:
            return response
        step = Step(body)
        if not body.get("stream"):
            step.accept(strict_json(await response.aread()), streaming=False)
            return response
        usage = (body.get("stream_options") or {}).get("include_usage") is True
        headers = response.headers.copy()
        headers.pop("content-encoding", None)
        headers.pop("content-length", None)
        return httpx.Response(response.status_code, headers=headers, request=request,
                              stream=CheckedStream(response, step, usage))


def chat_client(**kwargs):
    return ChatOpenAI(**kwargs, http_async_client=CheckedClient(), max_retries=0)
