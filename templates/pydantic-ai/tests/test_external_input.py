"""Worker-authorized external input and portable history."""
import copy
import unittest


def receipt(text):
    return {"content": [{"type": "text", "text": text}], "isError": False}


def context():
    return {
        "version": 1, "run_id": "run", "question_id": "question", "call_id": "ask",
        "history": [
            {"role": "user", "content": "compare"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "a", "name": "tool-a", "arguments": {"query": "sample-1"}, "key": "ka"},
                {"id": "b", "name": "tool-b", "arguments": {}, "key": "kb"},
                {"id": "ask", "name": "ask_user", "arguments": {"question": "quantity?"}},
            ]},
        ],
        "results": [
            {"id": "ask", "answer": "200"},
            {"id": "b", "invocation_id": "ib", "result": receipt("10")},
            {"id": "a", "invocation_id": "ia", "result": receipt("12")},
        ],
    }


class Restore(unittest.TestCase):
    def restore(self, ctx):
        from dual_agent.external_input import restore
        return restore(ctx, "run", "compare", {"tool-a", "tool-b"})

    def test_unordered_results_match_original_batch(self):
        messages = self.restore(context())
        self.assertEqual([(p.tool_call_id, p.content) for p in messages[-1].parts],
                         [("a", "12"), ("b", "10"), ("ask", "200")])

    def test_prior_ask_is_retained(self):
        ctx = context()
        ctx["history"].append({"role": "assistant", "content": "", "tool_calls": [
            {"id": "ask2", "name": "ask_user", "arguments": {"question": "delivery?"}}]})
        ctx["call_id"] = "ask2"
        ctx["results"].insert(0, {"id": "ask2", "answer": "today"})
        messages = self.restore(ctx)
        self.assertEqual(messages[-1].parts[0].content, "today")
        self.assertEqual(messages[-3].parts[-1].content, "200")

    def test_no_partial_or_mismatched_history(self):
        for mutate in (
            lambda c: c.update(run_id="other"),
            lambda c: c.update(call_id="a"),
            lambda c: c.update(version=2),
            lambda c: c["results"].pop(),
            lambda c: c["results"].append(c["results"][0]),
            lambda c: c["results"][1].update(invocation_id="ia"),
            lambda c: c["results"][2].update(result=None),
            lambda c: c["results"][2].update(id="other"),
            lambda c: c["results"][2]["result"].update(isError=True),
            lambda c: c["history"][0].update(content="other"),
            lambda c: c["history"][1]["tool_calls"][0].update(key="kb"),
            lambda c: c["history"][1]["tool_calls"][0].update(name="unselected"),
            lambda c: c["history"][1]["tool_calls"][2].update(key="illegal"),
        ):
            ctx = context()
            mutate(ctx)
            with self.subTest(change=mutate.__code__.co_firstlineno), self.assertRaises(ValueError):
                self.restore(ctx)


class ContinueTask(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from unittest.mock import AsyncMock
        self.channel = AsyncMock()
        self.channel.resume_context.return_value = None
        self.channel.ask.return_value = {"id": "q", "call_id": "ask2", "state": "registered", "expires_at": 4000000000}
        self.description = {"tools": [{"name": name, "inputSchema": {"type": "object"}} for name in ("tool-a", "tool-b")]}

    async def run_agent(self, model):
        from pydantic_ai import Agent
        from pydantic_ai.models.function import FunctionModel
        from pydantic_ai.usage import RunUsage, UsageLimits
        from dual_agent.external_input import run_task
        return await run_task(Agent(FunctionModel(model)), "compare", self.channel, ["tool-a", "tool-b"],
                              self.description, "run", RunUsage(), UsageLimits(request_limit=8, tool_calls_limit=16))

    async def test_question_preserves_prefix_and_does_not_repeat_tools(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        original = context()
        self.channel.resume_context.return_value = copy.deepcopy(original)

        def ask(messages, info):
            self.assertEqual(messages[-1].parts[-1].content, "200")
            return ModelResponse(parts=[ToolCallPart("ask_user", {"question": "delivery?"}, "ask2")])

        self.assertIsNone(await self.run_agent(ask))
        self.channel.request.assert_not_awaited()
        history = self.channel.ask.await_args.kwargs["history"]
        self.assertEqual(history[:-1], original["history"])
        self.assertNotIn("key", history[-1]["tool_calls"][0])

    async def test_prompt_and_dispatched_tools_register_together(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        self.channel.request.return_value = {"state": "dispatched", "id": "inv"}

        def ask(messages, info):
            return ModelResponse(parts=[ToolCallPart("tool-a", {"query": "sample-1"}, "a"),
                                        ToolCallPart("ask_user", {"question": "quantity?"}, "ask2")])

        self.assertIsNone(await self.run_agent(ask))
        args = self.channel.request.await_args.args
        self.assertEqual(args[0], "request")
        self.assertEqual(args[1]["key"], self.channel.ask.await_args.kwargs["history"][-1]["tool_calls"][0]["key"])

    async def test_nine_operations_and_question_fit_eight_worker_connections(self):
        import asyncio
        from pydantic_ai.messages import ModelResponse, ToolCallPart

        queries = [str(i) for i in range(9)]
        requests, effects, observed = {}, [], []
        connections = peak = 0
        busy = None

        def ask(messages, info):
            return ModelResponse(parts=[
                *(ToolCallPart("tool-a", {"query": q}, "call-" + q) for q in queries),
                ToolCallPart("ask_user", {"question": "quantity?"}, "ask2"),
            ])

        def complete():
            nonlocal busy
            busy = None

        async def worker(method, params):
            nonlocal connections, peak, busy
            connections += 1
            peak = max(peak, connections)
            try:
                if connections > 8:
                    raise ConnectionResetError("worker socket limit")
                await asyncio.sleep(.005)
                if method == "request":
                    q = params["arguments"]["query"]
                    self.assertNotIn(q, requests)
                    requests[q] = params["key"]
                    return dict(id=q, state="prepared")
                q = params["invocation_id"]
                if method == "input.observe":
                    self.assertEqual(busy, q)
                    observed.append(q)
                    return dict(id=q, state="dispatched")
                self.assertEqual(method, "advance")
                if busy is not None:
                    return dict(id=q, state="prepared")
                busy = q
                effects.append(q)
                if len(effects) == 1:
                    try:
                        await asyncio.Event().wait()
                    finally:
                        # The Worker stays busy after the client detaches.
                        asyncio.get_running_loop().call_later(.05, complete)
                complete()
                return dict(id=q, state="succeeded", result=receipt(q))
            finally:
                connections -= 1

        self.channel.request.side_effect = worker
        self.description["input_observe"] = True
        async with asyncio.timeout(5):
            self.assertIsNone(await self.run_agent(ask))
        self.assertLessEqual(peak, 4)
        self.assertEqual(connections, 0)
        self.assertEqual(observed, effects[:1])
        self.assertCountEqual(effects, queries)
        self.assertEqual(len(set(requests.values())), 9)
        self.channel.ask.assert_awaited_once()
        calls = self.channel.ask.await_args.kwargs["history"][-1]["tool_calls"]
        self.assertEqual([c.get("key") for c in calls], [requests[q] for q in queries] + [None])

    async def test_invalid_context_fails_before_model_or_dispatch(self):
        ctx = context()
        ctx["results"].pop()
        self.channel.resume_context.return_value = ctx

        def unexpected(messages, info):
            self.fail("model cannot see incomplete history")

        with self.assertRaises(ValueError):
            await self.run_agent(unexpected)
        self.channel.request.assert_not_awaited()
        self.channel.ask.assert_not_awaited()

    async def test_replayed_tool_blocked_even_with_new_id(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        self.channel.resume_context.return_value = context()

        def replay(messages, info):
            return ModelResponse(parts=[ToolCallPart("tool-a", {"query": "sample-1"}, "other")])

        with self.assertRaises(ValueError):
            await self.run_agent(replay)
        self.channel.request.assert_not_awaited()

    async def test_registered_question_ends_without_terminal_json(self):
        from contextlib import redirect_stdout
        import io
        import json
        from pydantic_ai import Agent
        from pydantic_ai.models.function import FunctionModel
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        from dual_agent.task import execute

        def ask(messages, info):
            return ModelResponse(parts=[ToolCallPart("ask_user", {"question": "quantity?"}, "ask2")])

        with redirect_stdout(io.TextIOWrapper(io.BytesIO())) as out:
            await execute(Agent(FunctionModel(ask)), "compare", "sid", self.channel, [],
                          description={"external_input": "1.0", "tools": []}, run_id="run")
        self.assertEqual([json.loads(line)["type"] for line in out.buffer.getvalue().splitlines()], ["usage"])

    async def test_restored_tools_need_verification(self):
        from contextlib import redirect_stdout
        import io
        import json
        from pydantic_ai import Agent
        from pydantic_ai.models.function import FunctionModel
        from pydantic_ai.messages import ModelResponse, TextPart
        from dual_agent.task import execute

        def finish(messages, info):
            return ModelResponse(parts=[TextPart("2000")])

        self.channel.resume_context.return_value = context()
        self.channel.request.return_value = {"verified": True, "required_tool_count": 2}
        with redirect_stdout(io.TextIOWrapper(io.BytesIO())) as out:
            await execute(Agent(FunctionModel(finish)), "compare", "sid", self.channel, ["tool-a", "tool-b", "ask_user"],
                          description=self.description, run_id="run")
        self.channel.request.assert_awaited_once_with("verify_required", {"requirements": [
            {"tool": "tool-a", "arguments": {"query": "sample-1"}}, {"tool": "tool-b", "arguments": {}}]})
        self.assertEqual(len(json.loads(out.buffer.getvalue().splitlines()[-1])["result"]["evidence"]), 2)

    async def test_deferred_calls_share_the_existing_tool_budget(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart

        def oversized(messages, info):
            return ModelResponse(parts=[ToolCallPart("tool-a", {"query": str(i)}, f"c{i}") for i in range(17)])

        self.channel.request.return_value = {"id": "inv", "state": "failed"}
        with self.assertRaises(ValueError):
            await self.run_agent(oversized)
        self.channel.request.assert_not_awaited()

    async def test_same_batch_duplicate_never_dispatches(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart

        def duplicate(messages, info):
            return ModelResponse(parts=[ToolCallPart("tool-a", {"query": "same"}, cid) for cid in ("a", "b")])

        self.channel.request.return_value = {"id": "inv", "state": "failed"}
        with self.assertRaises(ValueError):
            await self.run_agent(duplicate)
        self.channel.request.assert_not_awaited()

    async def test_next_batch_cannot_repeat_same_operation(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart

        def duplicate(messages, info):
            return ModelResponse(parts=[ToolCallPart("tool-a", {"query": "same"}, str(len(messages)))])

        self.channel.request.return_value = {"id": "inv", "state": "succeeded", "result": receipt("done")}
        with self.assertRaises(ValueError):
            await self.run_agent(duplicate)
        self.assertEqual(self.channel.request.await_count, 1)

    async def test_oversized_registration_fails_before_dispatch(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart, TextPart

        def large(messages, info):
            return ModelResponse(parts=[TextPart("大" * 21800), ToolCallPart("tool-a", {}, "next"),
                                        ToolCallPart("ask_user", {"question": "quantity?"}, "ask2")])

        self.channel.request.return_value = {"state": "dispatched", "id": "inv"}
        with self.assertRaises(ValueError):
            await self.run_agent(large)
        self.channel.request.assert_not_awaited()
        self.channel.ask.assert_not_awaited()

    def test_registration_counts_and_frame_bytes_include_envelope(self):
        from dios_sdk import encoded
        from dual_agent.external_input import preflight
        call = {"id": "ask", "name": "ask_user", "arguments": {"question": "q"}}
        prompt = {"role": "user", "content": ""}
        last = {"role": "assistant", "content": "", "tool_calls": [call]}
        params = dict(question="q", call_id="ask", history=[prompt, last])
        envelope = {"method": "input.ask", "params": params}
        prompt["content"] = "x" * (65535 - len(encoded(envelope)))
        preflight(params)
        prompt["content"] += "x"
        with self.assertRaises(ValueError):
            preflight(params)
        prompt["content"] = "ok"
        with self.assertRaises(ValueError):
            preflight(params | {"history": [prompt] + [last] * 128})
        last["tool_calls"] = [call] * 130
        with self.assertRaises(ValueError):
            preflight(params)

    async def test_denied_tool_preserves_approval_category(self):
        import asyncio
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        from dios_sdk import WorkloadError
        from dual_agent.task import failure_code

        def invoke(messages, info):
            return ModelResponse(parts=[ToolCallPart("tool-a", {}, "request")])

        for failure in (None, WorkloadError("TOOL_APPROVAL_DENIED")):
            self.channel.request.return_value = {"state": "denied", "id": "inv"}
            self.channel.request.side_effect = failure
            with self.assertRaises(Exception) as caught:
                await asyncio.create_task(self.run_agent(invoke))
            self.assertEqual(failure_code(caught.exception), "TOOL_APPROVAL_DENIED")


class PendingDispatch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import asyncio
        from unittest.mock import AsyncMock
        from dual_agent.external_input import Call
        self.started = asyncio.Event()
        self.closed = asyncio.Event()
        self.release = asyncio.Event()
        self.methods = []
        self.observation = {"id": "i", "state": "dispatched"}
        self.call = Call(id="c", name="tool-a", arguments={}, key="one")
        self.channel = AsyncMock()
        self.channel.request.side_effect = self.request

    async def request(self, method, params):
        self.methods.append(method)
        if method == "request":
            return {"id": "i", "state": "prepared"}
        self.assertEqual(params, {"invocation_id": "i"})
        if method == "advance":
            self.started.set()
            try:
                await self.release.wait()
                return {"id": "i", "state": "succeeded", "result": receipt("late")}
            finally:
                self.closed.set()
        self.assertEqual(method, "input.observe")
        self.assertTrue(self.started.is_set())
        return self.observation

    async def test_blocked_advance_detaches_only_after_observed_dispatch(self):
        import asyncio
        from dual_agent.external_input import submit
        async with asyncio.timeout(2):
            self.assertIsNone(await submit(self.channel, self.call, True, observe=True))
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.methods, ["request", "advance", "input.observe"])

    async def test_failed_observation_does_not_retry_dispatch(self):
        from dual_agent.external_input import submit
        self.observation["state"] = "failed"
        with self.assertRaises(ValueError):
            await submit(self.channel, self.call, True, observe=True)
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.methods, ["request", "advance", "input.observe"])

    async def test_wrong_invocation_never_registers(self):
        from dual_agent.external_input import submit
        self.observation["id"] = "other"
        with self.assertRaises(ValueError):
            await submit(self.channel, self.call, True, observe=True)
        self.assertTrue(self.closed.is_set())

    async def test_old_worker_waits_for_original_call(self):
        import asyncio
        from dual_agent.external_input import submit
        task = asyncio.create_task(submit(self.channel, self.call, True))
        async with asyncio.timeout(2):
            await self.started.wait()
            await asyncio.sleep(.25)
            self.assertFalse(task.done())
            self.release.set()
            self.assertEqual((await task).content, "late")
        self.assertEqual(self.methods, ["request", "advance"])
