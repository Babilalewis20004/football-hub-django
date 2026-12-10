"""An offline stand-in model for load tests (`ASSISTANT_MODEL=loadtest:stream`).

It behaves like a real turn without calling any provider: one tool call
(get_user_profile, which hits the database through sync_to_async), then a
~120-token answer streamed in small chunks with a short pause between them.
That exercises everything the server does per turn (auth, guardrails,
persistence, tool execution, SSE streaming) at zero cost, so a load test
measures this deployment rather than a provider.

Only usable with ASSISTANT_ALLOW_LOADTEST_MODEL=True (check assistant.E004),
so it can never answer real readers by accident.
"""
import asyncio

from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

LOADTEST_MODEL = 'loadtest:stream'
CHUNK_DELAY_SECONDS = 0.02
ANSWER = (
    'Load test reply. ' + ' '.join(f'word{i}' for i in range(110)) + '. '
    'Read [an example](/post/example/) for more.'
)


async def _stream(messages, info: AgentInfo):
    already_called = any(
        isinstance(part, ToolReturnPart) for message in messages for part in getattr(message, 'parts', [])
    )
    if not already_called:
        yield {0: DeltaToolCall(name='get_user_profile', json_args='{}', tool_call_id='loadtest-1')}
        return
    words = ANSWER.split(' ')
    for start in range(0, len(words), 3):
        yield ' '.join(words[start:start + 3]) + ' '
        await asyncio.sleep(CHUNK_DELAY_SECONDS)


def loadtest_model() -> FunctionModel:
    return FunctionModel(stream_function=_stream, model_name=LOADTEST_MODEL)
