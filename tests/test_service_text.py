import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage, ToolMessage

from app.main import create_app, lifespan
from app.core.agent import AgentService
from app.core.response_formatter import ResponseFormatter
from app.schemas import ChatCompletionChunk, ChatCompletionResponse, ExtendedChatRequest

CHAT = "/v1/chat/completions"
BODY = dict(model="test", messages=[dict(role="user", content="?")])
EVENT = dict(id="1", source="local", type="test")
DONE = "data: [DONE]\n\n"


async def replay(items, **kwargs):
    for item in items:
        if isinstance(item, BaseException):
            raise item
        yield item


class TextTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch("app.main.get_mcp_client"))
        app = create_app()
        await self.enterAsyncContext(lifespan(app))
        self.store = app.state.session_store
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        self.http = await self.enterAsyncContext(AsyncClient(transport=transport, base_url="http://test"))
        self.chat = AsyncMock()
        for route in ("chat", "events"):
            self.enterContext(patch(f"app.api.routes.{route}.get_agent_service")).return_value.chat = self.chat
        self.fmt = ResponseFormatter("test")
        self.ok = self.fmt.format_response("好")
        self.chat.return_value = self.ok

    async def test_request(self):
        for n in ("2", "true", "1.0", '"1"', "null", '2,"n":1'):
            raw = json.dumps(BODY)[:-1] + ',"n":' + n + '}'
            r = await self.http.post(CHAT, content=raw, headers={"content-type": "application/json"})
            self.assertEqual(r.status_code, 422, n)
        self.chat.assert_not_called()
        for body in (BODY, dict(BODY, n=1)):
            self.assertEqual((await self.http.post(CHAT, json=body)).status_code, 200)
        self.assertEqual((await self.http.post("/v1/events", json=EVENT)).json()["status"], "processed")
        await self.http.post(CHAT, json=dict(BODY, session_id="id", messages=[dict(role="system", content="?")]))
        self.assertFalse(await self.store.list_sessions())
        for schema in (ChatCompletionResponse, ChatCompletionChunk):
            choices = schema.model_json_schema()["properties"]["choices"]
            self.assertEqual((choices["minItems"], choices["maxItems"]), (1, 1))

    async def test_consumers(self):
        answer = self.ok.choices[0]
        for choices in ([], [answer] * 2, [answer.model_copy(update={"finish_reason": None})],
                        [answer.model_copy(update={"index": False})]):
            self.chat.return_value = self.ok.model_copy(update={"choices": choices})
            for path, body in ((CHAT, BODY), (CHAT, dict(BODY, session_id="id")), ("/v1/events", EVENT)):
                self.assertGreaterEqual((await self.http.post(path, json=body)).status_code, 500)
            self.assertFalse(await self.store.list_sessions())
        with self.assertRaises(ValueError):
            self.fmt.format_response(" ")

    async def test_tail(self):
        part, stop = self.fmt._format_content_chunk("好"), self.fmt._format_finish_chunk()
        multi = json.loads(stop[6:])
        multi["choices"].append(json.loads(part[6:])["choices"][0])
        body = dict(BODY, stream=True, session_id="id")
        for tail in ([], [DONE], [stop], [stop, DONE, part], [stop, DONE, DONE], [stop, stop, DONE],
                     [stop, DONE, ConnectionError()], [stop, DONE.replace("]", "]x")],
                     ["data: " + json.dumps(multi) + "\n\n", DONE], ['data: {"choices":[]}\n\n', DONE],
                     [stop.replace('"index":0', '"index":1,"index":0'), DONE],
                     *([stop.replace('"index":0', '"index":' + i), DONE] for i in ("1", "false", "0.0"))):
            self.chat.return_value = replay([part] + tail)
            response = await self.http.post(CHAT, json=body)
            self.assertEqual(response.text, part, tail)
            self.assertFalse(await self.store.list_sessions())
        self.chat.return_value = replay([part, stop, DONE])
        self.assertEqual((await self.http.post(CHAT, json=body)).text, part + stop + DONE)
        self.assertEqual([m.content for m in await self.store.get_messages("id")], ["?", "好"])

    async def test_root(self):
        service = AgentService(None)
        req = service.preprocessor.process(ExtendedChatRequest(**BODY))
        args = req, req.messages, ["tool"], self.fmt
        final = AIMessage(content="root", response_metadata={"finish_reason": "stop"})
        start = dict(event="on_chain_start", run_id="r", parent_ids=[])
        child = dict(event="on_chat_model_stream", parent_ids=["r"], data={"chunk": AIMessage(content="child")})
        end = dict(start, event="on_chain_end", data={"output": {"messages": [None, final]}})
        with patch("app.core.agent.service_llm"), patch("app.core.agent.create_deep_agent") as create:
            agent = create.return_value
            pending = final.model_copy(update={"tool_calls": [dict(name="tool", args={}, id="x")]})
            for messages in ([final], [None, ToolMessage(content="tool", tool_call_id="x")],
                             [None, AIMessage(content="old")], [None, pending], [None, pending, final]):
                agent.ainvoke = AsyncMock(return_value={"messages": messages})
                with self.assertRaises(ValueError):
                    await service._invoke_chat(*args)
            for suffix in ([], [end, end], [dict(end, run_id="other")], [end, child], [end, asyncio.CancelledError()]):
                agent.astream_events.return_value = replay([start, child] + suffix)
                with self.assertRaises((ValueError, asyncio.CancelledError)):
                    async for s in service._stream_chat(*args):
                        self.assertNotIn(DONE, s)
            agent.astream_events.return_value = replay([start, child, dict(child, event="on_chat_model_end"), end])
            text = "".join([s async for s in service._stream_chat(*args)])
            self.assertIn("root", text)
            self.assertNotIn("child", text)
