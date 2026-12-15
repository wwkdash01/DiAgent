"""Fixed, content-free trace fields. The deploying process owns its provider."""
import asyncio
import re
from contextlib import ExitStack, contextmanager, suppress

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator


def parent_context(values):
    # No ambient parent, baggage or tracestate from the inbound request.
    if len(values) == 1 and len(values[0]) == 55 and values[0].startswith("00-"):
        with suppress(Exception):
            return TraceContextTextMapPropagator().extract({"traceparent": values[0]}, context=Context())
    return Context()


def identifiers(**fields):
    return {"dios." + key: value for key, value in fields.items()
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_:@.-]{1,128}", value)}


class Record:
    def __init__(self):
        self.span = None

    def event(self, name):
        if self.span is not None:
            with suppress(Exception):
                self.span.add_event(name)

    def failed(self):
        self.event("agent.failed")
        if self.span is not None:
            with suppress(Exception):
                self.span.set_status(trace.StatusCode.ERROR)


@contextmanager
def operation(name, *, context=None, attributes=None):
    # Close the SDK scope without passing it the application exception.
    record = Record()
    stack = ExitStack()
    with suppress(Exception):
        record.span = stack.enter_context(trace.get_tracer("dual_agent").start_as_current_span(
            name, context=context, attributes=attributes,
            record_exception=False, set_status_on_exception=False))
    try:
        yield record
    except (asyncio.CancelledError, GeneratorExit):
        record.event("agent.cancelled")
        raise
    except Exception:
        record.failed()
        raise
    finally:
        with suppress(Exception):
            stack.close()


def capability(provider):
    from pydantic_ai.capabilities import AbstractCapability

    class Timings(AbstractCapability):
        async def wrap_model_request(self, ctx, *, request_context, handler):
            with operation("agent.model", attributes={"gen_ai.provider.name": provider}):
                return await handler(request_context)

        async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
            kind = "skill" if call.tool_name == "load_skill" else "mcp"
            with operation("agent.tool", attributes={"agent.tool.kind": kind}):
                return await handler(args)

    return Timings()


class AgentProvider(trace.TracerProvider):
    """Allow-list this template in a dedicated process before installing an SDK.

    Third-party MCP tracers can otherwise attach tool names and exception text.
    """

    def __init__(self, provider):
        self.provider = provider

    def get_tracer(self, instrumenting_module_name, *args, **kwargs):
        if instrumenting_module_name != "dual_agent":
            return trace.NoOpTracer()
        return self.provider.get_tracer(instrumenting_module_name, *args, **kwargs)
