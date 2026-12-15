"""A Service grant is valid for one turn and exactly one MCP endpoint."""
import secrets
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from dual_agent.runtime import Config
from dual_agent.service import app

GATEWAY = "http://gateway:8080/v1/service-tools/mcp"


class Ingress(unittest.TestCase):
    def test_auth_before_opening_tool_stream(self):
        config = Config(provider="openai", model="demo", base_url="http://mock/v1",
                        tools=["tool-a"], tool_gateway=GATEWAY)
        grant = "Bearer " + secrets.token_urlsafe(32)
        with patch("dual_agent.runtime.configuration", return_value=(config, secrets.token_hex())), TestClient(app()) as client:
            self.assertEqual(client.get("/health").status_code, 200)
            for headers in ([], [("Authorization", "Bearer a.b.c")],
                            [("Authorization", grant)] * 2, [("Authorization", grant + "x")]):
                response = client.post("/v1/runs", headers=headers, json={})
                self.assertEqual(response.status_code, 401)
                self.assertNotIn(grant, response.text)
            response = client.post("/v1/runs", headers={"Authorization": grant},
                                   json={"tool_gateway": "http://other/"})
            self.assertEqual(response.status_code, 400)


class Transport(unittest.IsolatedAsyncioTestCase):
    async def test_only_configured_route_receives_auth(self):
        from dual_agent.runtime import service_transport

        grant = "Bearer " + secrets.token_urlsafe(32)
        transport = service_transport(GATEWAY, grant)
        async with transport.httpx_client_factory(follow_redirects=True) as client:
            self.assertFalse(client.follow_redirects)
            hook, = client.event_hooks["request"]
            request = client.build_request("POST", GATEWAY)
            await hook(request)
            self.assertTrue(request.headers["authorization"] == grant)
            for url in (GATEWAY + "?q=1", GATEWAY.replace("gateway", "outside"), "http://gateway:8080/other"):
                request = client.build_request("POST", url)
                with self.assertRaises(ValueError):
                    await hook(request)
                self.assertNotIn("authorization", request.headers)


class EventSubset(unittest.IsolatedAsyncioTestCase):
    async def test_internal_outcome_is_not_sent_to_dios(self):
        import json
        from ag_ui.core import ReasoningEncryptedValueEvent, RunErrorEvent, RunStartedEvent
        from dual_agent.service import stream

        class Rejected:
            async def run_stream(self, **kwargs):
                yield RunStartedEvent(thread_id="thread", run_id="turn")
                yield ReasoningEncryptedValueEvent(subtype="message", entityId="id", encryptedValue="private")
                yield RunErrorEvent(message="upstream detail")

        events = [json.loads(chunk[5:]) async for chunk in stream(Rejected())]
        self.assertEqual([e["type"] for e in events], ["RUN_STARTED", "RUN_ERROR"])
        self.assertNotIn("upstream detail", str(events))


class ToolCatalog(unittest.TestCase):
    def test_deployment_can_narrow_service_catalog(self):
        config = dict(provider="openai", model="demo", base_url="http://mock/v1", tool_gateway=GATEWAY)
        names = [f"tool-{n}" for n in range(65)]
        for count in (23, 48, 64):
            self.assertEqual(len(Config(**config, tools=names[:count]).tools), count)
        for changes in (dict(tool_limit=22, tools=names[:23]), dict(tools=names),
                        dict(tool_limit=65), dict(tool_limit=True)):
            with self.assertRaises(ValueError):
                Config(**config, **changes)

    def test_task_keeps_worker_profile_limit(self):
        import json
        from dual_agent.runtime import configuration
        config = dict(provider="openai", model="demo", base_url="http://mock/v1",
                      tools=[f"tool-{n}" for n in range(17)])
        with patch("pathlib.Path.read_bytes", return_value=json.dumps(config).encode()), self.assertRaises(ValueError):
            configuration()
