"""The base image has the OTel API only. Verify fail-open and propagation here."""
import asyncio
import unittest
from unittest.mock import MagicMock, patch

from opentelemetry import trace

PARENT = "00-" + "1" * 32 + "-" + "2" * 16 + "-01"


class Tracing(unittest.IsolatedAsyncioTestCase):
    def test_context_requires_one_valid_internal_parent(self):
        from dual_agent.tracing import parent_context
        parent = trace.get_current_span(parent_context([PARENT])).get_span_context()
        self.assertTrue(parent.is_remote)
        self.assertEqual(parent.trace_id, int("1" * 32, 16))
        self.assertFalse(parent.trace_state)
        invalid = [[], ["garbage"], [PARENT, PARENT], [PARENT.replace("1" * 32, "0" * 32)],
                   [PARENT.replace("2" * 16, "0" * 16)]]
        invalid.extend([version + PARENT[2:]] for version in ("01", "fe", "ff"))
        for values in invalid:
            with self.subTest(values=values):
                self.assertFalse(trace.get_current_span(parent_context(values)).get_span_context().is_valid)

    async def test_provider_failures_cannot_replace_results_or_cancellation(self):
        from dual_agent.tracing import operation
        tracer = MagicMock()
        span = tracer.start_as_current_span.return_value.__enter__.return_value
        span.add_event.side_effect = RuntimeError("private event detail")
        span.set_status.side_effect = RuntimeError("private status detail")
        tracer.start_as_current_span.return_value.__exit__.side_effect = RuntimeError("private end detail")
        with patch.object(trace, "get_tracer", side_effect=[RuntimeError("start"), tracer, tracer]):
            with operation("agent.task") as record:
                record.event("agent.first_output")
            with operation("agent.model") as record:
                record.event("agent.first_output")
            with self.assertRaises(asyncio.CancelledError):
                with operation("agent.tool"):
                    raise asyncio.CancelledError
        self.assertFalse(tracer.start_as_current_span.call_args.kwargs["record_exception"])
        self.assertFalse(tracer.start_as_current_span.call_args.kwargs["set_status_on_exception"])

    async def test_approval_wait_follows_first_observation_without_delaying_dispatch(self):
        from unittest.mock import AsyncMock
        from dual_agent.external_input import Call, submit

        order = []
        channel = AsyncMock()
        channel.request.return_value = dict(id="i", state="awaiting_approval")

        async def observe(client, identifier):
            order.append("observe")
            state = "awaiting_approval" if len(order) == 1 else "dispatched"
            return dict(id=identifier, state=state)

        async def wait(delay):
            order.append(delay)

        call = Call(id="call", name="tool-a", arguments={}, key="once")
        with patch("dual_agent.external_input.observe_advance", observe), patch("asyncio.sleep", wait):
            self.assertIsNone(await submit(channel, call, True, observe=True))
        self.assertEqual(order, ["observe", .2, "observe"])
        channel.request.assert_awaited_once()
