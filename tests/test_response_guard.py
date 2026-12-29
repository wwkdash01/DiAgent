import asyncio
import gzip
import json
import unittest

from deepagents import create_deep_agent

from app.llm.openai_adapter import OpenAIAdapter
from app.llm.vllm_adapter import VLLMAdapter

MESSAGES = [{"role": "user", "content": "?"}]
DONE = "data: [DONE]\n\n"
TEXT = {"role": "assistant", "content": "好"}


def packet(*choices, **extra):
    return json.dumps(dict(choices=choices, model="test", **extra), ensure_ascii=False)


def frame(delta, finish=None, index=0):
    return "data: " + packet(dict(index=index, delta=delta, finish_reason=finish)) + "\n\n"


class ModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.compressed = self.cut = False
        server = await self.enterAsyncContext(await asyncio.start_server(self.respond, "127.0.0.1", 0))
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
        self.adapters = [cls("test", api_key="test", base_url=url) for cls in (OpenAIAdapter, VLLMAdapter)]
        for adapter in self.adapters:
            self.addAsyncCleanup(adapter.client.root_async_client.close)

    async def respond(self, reader, writer):
        headers = (await reader.readuntil(b"\r\n\r\n")).lower()
        length = int(headers.split(b"content-length: ")[1].splitlines()[0])
        req = json.loads(await reader.readexactly(length))
        self.requests.append(req)
        mime = "text/event-stream" if req.get("stream") else "application/json"
        body = self.body.encode()
        if self.compressed:
            mime += "\r\nContent-Encoding: gzip"
            body = gzip.compress(body)
        size = len(body) + int(self.cut)
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\nContent-Length: {size}\r\nConnection: close\r\n\r\n".encode())
        split = body.find("好".encode()) + 1
        writer.write(body[:split])
        await asyncio.sleep(0.002)
        writer.write(body[split:])
        writer.close()
        await writer.wait_closed()

    async def test_ordinary(self):
        ok = dict(message=TEXT, finish_reason="stop")
        for adapter in self.adapters:
            self.body = packet(ok)
            self.assertEqual(await adapter.invoke(MESSAGES), "好")
            count = len(self.requests)
            for n in (2, True, "1", 1.0):
                with self.subTest(n=n), self.assertRaises(Exception):
                    await adapter.invoke(MESSAGES, n=n)
            self.assertEqual(len(self.requests), count)
            for self.body in (packet(ok, ok), packet(dict(ok, finish_reason="length")),
                              packet(dict(ok, index=False)), packet(dict(ok, message=dict(TEXT, refusal="no"))),
                              packet(ok).replace('"choices"', '"choices":[],"choices"')):
                with self.subTest(body=self.body), self.assertRaises(Exception):
                    await adapter.invoke(MESSAGES)
            self.assertEqual(len(self.requests), count + 5)

    async def test_stream(self):
        first, stop = frame(TEXT), frame({}, "stop")
        usage = 'data: {"choices":[],"usage":{"total_tokens":1}}\n\n'
        for adapter in self.adapters:
            self.body = first + stop + usage + DONE
            for self.compressed in (True, False):
                self.assertEqual("".join([s async for s in adapter.stream(MESSAGES, stream_usage=True)]), "好")
            self.body = first + stop + usage.replace('"usage"', '"delta":{},"usage"') + DONE
            with self.subTest(body=self.body), self.assertRaises(Exception):
                async for _ in adapter.stream(MESSAGES, stream_usage=True):
                    pass
            for self.body in (first, first + DONE, first + stop, first + stop + DONE + "junk",
                              first + stop + DONE * 2, first + stop + usage + DONE,
                              first + frame({}, "stop", 1) + DONE, first + stop * 2 + DONE,
                              first + frame({}, "stop", 0.0) + DONE, first + stop + DONE.rstrip(),
                              first + stop.replace('"index"', '"index":1,"index"') + DONE):
                with self.subTest(body=self.body):
                    await self.assert_broken(adapter)
            self.body = first + stop + DONE
            self.cut = True
            await self.assert_broken(adapter)
            self.cut = False

    async def assert_broken(self, adapter):
        count = len(self.requests)
        received = []
        with self.assertRaises(Exception):
            async for chunk in adapter.client.astream(MESSAGES, stream_usage=False):
                received.append(chunk)
        self.assertEqual(len(self.requests), count + 1)
        self.assertEqual([c.content for c in received], ["好"])
        self.assertFalse(received[0].response_metadata.get("finish_reason"))

    async def test_tools(self):
        def lookup():
            """Look up a value."""
        calls = [dict(index=i, id=str(i), type="function", function=dict(name="lookup", arguments="{"))
                 for i in range(2)]
        begin = frame(dict(tool_calls=calls))
        end = frame(dict(tool_calls=[dict(index=i, function=dict(arguments="}")) for i in (1, 0)]),
                    "tool_calls")
        for adapter in self.adapters:
            model = adapter.client.bind_tools([lookup])
            self.body = begin + end + DONE
            chunks = [c async for c in model.astream(MESSAGES)]
            self.assertEqual(len(sum(chunks[1:], chunks[0]).tool_calls), 2)
            for self.body in (begin + frame({}, "tool_calls") + DONE, begin + end + DONE + "bad",
                              begin + frame(TEXT, "stop") + DONE):
                with self.subTest(body=self.body), self.assertRaises(Exception):
                    async for _ in model.astream(MESSAGES):
                        pass

    async def test_real_agent(self):
        seen = []

        def lookup():
            """Look up a value."""
            seen.append(1)
            return "ok"

        call = dict(id="one", type="function", function=dict(name="lookup", arguments="{}"))
        bad = dict(message=dict(role="assistant", tool_calls=[call]), finish_reason="tool_calls")
        self.body = packet(bad, bad)
        agent = create_deep_agent(model=self.adapters[0].client, tools=[lookup])
        with self.assertRaises(Exception):
            await agent.ainvoke({"messages": MESSAGES}, config={"recursion_limit": 15})
        self.assertEqual((len(self.requests), seen), (1, []))
