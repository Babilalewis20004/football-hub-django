import asyncio
import json

from django.core.cache import cache
from django.test import override_settings
from pydantic_ai.messages import ModelResponse, TextPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

# The assistant switched on for everyone, generous limits, offline model id.
ENABLED = override_settings(
    ASSISTANT_ENABLED=True,
    ASSISTANT_STAFF_ONLY=False,
    ASSISTANT_MODEL='test',
    ASSISTANT_FALLBACK_MODEL='',
    ASSISTANT_RATE_LIMIT_PER_MINUTE=100,
    ASSISTANT_RATE_LIMIT_PER_DAY=1000,
    ASSISTANT_DAILY_TOKEN_BUDGET=1_000_000,
    ASSISTANT_MONTHLY_BUDGET_USD=1000.0,
    ASSISTANT_INPUT_PRICE_PER_MTOK=1.0,
    ASSISTANT_OUTPUT_PRICE_PER_MTOK=2.0,
)


def reset_cache():
    """Empty this site's cache entries between tests.

    With the local-memory cache this is cache.clear(). With the Redis cache
    (the redis test mode) clear() would run FLUSHDB, which the fh_cache ACL
    user may not run (W0); only the site's own "fh:<version>:*" keys are
    deleted instead, which is also all the cache user can reach."""
    client_factory = getattr(cache, '_cache', None)
    if client_factory is None or not hasattr(client_factory, 'get_client'):
        cache.clear()
        return
    client = client_factory.get_client(write=True)
    keys = list(client.scan_iter(match=cache.make_key('*'), count=500))
    for start in range(0, len(keys), 500):
        client.delete(*keys[start:start + 500])


def tool_returns(messages):
    """Every ToolReturnPart the model has been shown so far."""
    return [part for message in messages for part in getattr(message, 'parts', []) if isinstance(part, ToolReturnPart)]


def text_model(*chunks, record=None):
    """Streams the given text chunks; records the messages it was sent."""
    async def stream(messages, info: AgentInfo):
        if record is not None:
            record.append(messages)
        for chunk in chunks:
            yield chunk
    return FunctionModel(stream_function=stream)


def tool_then_text_model(tool_name, args, answer, record=None):
    """First request: call `tool_name`. Second: stream `answer`."""
    async def stream(messages, info: AgentInfo):
        if record is not None:
            record.append(messages)
        if not tool_returns(messages):
            yield {0: DeltaToolCall(name=tool_name, json_args=json.dumps(args), tool_call_id='call-1')}
        else:
            yield answer
    return FunctionModel(stream_function=stream)


def endless_tool_model():
    """Calls a tool on every request, forever."""
    async def stream(messages, info: AgentInfo):
        n = len(tool_returns(messages))
        yield {0: DeltaToolCall(name='get_user_profile', json_args='{}', tool_call_id=f'call-{n}')}
    return FunctionModel(stream_function=stream)


def failing_model():
    async def stream(messages, info: AgentInfo):
        raise RuntimeError('provider exploded')
        yield ''  # pragma: no cover - makes this an async generator
    return FunctionModel(stream_function=stream)


def stalling_model(first_chunk):
    """Streams one chunk, then hangs (until the run is cancelled)."""
    async def stream(messages, info: AgentInfo):
        yield first_chunk
        await asyncio.sleep(60)
        yield 'never'
    return FunctionModel(stream_function=stream)


def summary_model(text):
    def respond(messages, info: AgentInfo):
        return ModelResponse(parts=[TextPart(text)])
    return FunctionModel(function=respond)


def parse_sse(body: bytes) -> list[tuple[str, dict]]:
    events = []
    for block in body.decode().split('\n\n'):
        if not block.strip():
            continue
        lines = dict(line.split(': ', 1) for line in block.split('\n'))
        events.append((lines['event'], json.loads(lines['data'])))
    return events


async def read_stream(response) -> list[tuple[str, dict]]:
    chunks = [chunk async for chunk in response.streaming_content]
    return parse_sse(b''.join(chunks))
