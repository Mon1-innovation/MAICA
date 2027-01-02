"""
Import layer 3.1
Some convenience things, many minor LLM usages will need them.
"""

import asyncio
import orjson

from typing import *
from pydantic import BaseModel, Field, model_validator
from dataclasses import dataclass
from contextlib import asynccontextmanager
from openai import AsyncStream
from openai.types.responses import Response, ResponseStreamEvent
from .connection_utils import AiConnectionManager
from .maica_utils import *
from .stream_buffer import StreamBuffer
from .usage_utils import get_value, record_model_usage

class ToolCall(BaseModel):
    type: str = "function_call"
    call_id: str
    name: str
    arguments: dict = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def auto_compat(cls, data: Any):
        if isinstance(data, dict):
            if data.get("input") and not data.get("arguments"):
                data["arguments"] = data["input"]
            if data.get("function") and not data.get("name"):
                data["name"] = data["function"]

            if isinstance(data.get("arguments"), str):
                data["arguments"] = orjson.loads(data["arguments"])

        return data
    
    def repeats(self, previous: Optional["ToolCall"]) -> bool:
        """Compare consecutive calls independently of their provider-assigned IDs."""
        return previous is not None and self.name == previous.name and self.arguments == previous.arguments

    def openai_dump(self):
        dumped = self.model_dump()
        arguments = dumped.get("arguments")

        if arguments is not None and not isinstance(arguments, str):
            dumped["arguments"] = orjson.dumps(arguments).decode()

        return dumped

async def parse_responses_output(
    resp: Response | AsyncStream[ResponseStreamEvent],
    *,
    conn: AiConnectionManager | None = None,
    request: dict | None = None,
) -> Tuple[
    asyncio.Task,
    AsyncIterator[str],
    AsyncIterator[str],
    AsyncIterator[ToolCall],
]:
    """
    Returns:
        reasoning_stream: async iterator[str]
        content_stream: async iterator[str]
        tool_call_stream: async iterator[dict]
    """

    reasoning_q: StreamBuffer[str] = StreamBuffer()
    content_q: StreamBuffer[str] = StreamBuffer()
    tool_q: StreamBuffer[ToolCall] = StreamBuffer()

    tool_calls: dict[str, ToolCall] = {}
    stream_response = None
    completed = False
    text_bytes = argument_bytes = 0

    def handle_tool_item(item: Any):
        """Extract completed tool calls without replaying completed text."""
        t = get_value(item, "type")

        if t in ("tool_call", "function_call", "function"):
            if get_value(item, "status") != "completed":
                return

            if isinstance(item, BaseModel):
                item = item.model_dump()
            elif not isinstance(item, dict):
                item = {
                    key: get_value(item, key)
                    for key in ("type", "call_id", "name", "arguments")
                }
            tool_call = ToolCall.model_validate(item)

            if tool_call.call_id not in tool_calls:
                tool_calls[tool_call.call_id] = tool_call
                tool_q.put_nowait(tool_call)
            return

        for key in ("output", "item"):
            nested = get_value(item, key)
            if nested is None or nested is item:
                continue
            if isinstance(nested, (list, tuple)):
                for nested_item in nested:
                    handle_tool_item(nested_item)
            else:
                handle_tool_item(nested)

    def handle_stream_event(event: ResponseStreamEvent | dict):
        """Stream text deltas, while taking tools only from completed items."""
        nonlocal stream_response, completed, text_bytes, argument_bytes
        t = get_value(event, "type") or ""
        delta = get_value(event, "delta")

        # Providers report cumulative usage. Keep just the last report.
        response = get_value(event, "response")
        if get_value(response, "usage") is not None:
            stream_response = response
        elif get_value(event, "usage") is not None:
            stream_response = event
        elif stream_response is None:
            stream_response = response

        if isinstance(delta, str):
            if "function_call_arguments" in t:
                argument_bytes += len(delta.encode())
            else:
                text_bytes += len(delta.encode())
            if "reasoning" in t:
                reasoning_q.put_nowait(delta)
            elif "output_text" in t or t in ("text", "output_text"):
                content_q.put_nowait(delta)

        # Tool calls are complete on output_item.done. response.completed is
        # also accepted as a fallback, with call_id de-duplication.
        if t == "response.output_item.done":
            handle_tool_item(get_value(event, "item"))
        elif t == "response.completed":
            completed = True
            handle_tool_item(response)
        elif t in ("tool_call", "function_call", "function"):
            handle_tool_item(event)

    def handle_non_stream_item(item: Response | dict):
        t = get_value(item, "type")

        if t == "message":
            for content_item in get_value(item, "content", []) or []:
                handle_non_stream_item(content_item)
            return

        if t == "reasoning":
            for key in ("summary", "content"):
                for reasoning_item in get_value(item, key, []) or []:
                    handle_non_stream_item(reasoning_item)
            text = get_value(item, "text")
            if text:
                reasoning_q.put_nowait(text)
            return

        # reasoning
        if t and ("reasoning" in t or t == "summary_text"):
            text = get_value(item, "text", "")
            if text:
                reasoning_q.put_nowait(text)

        # content
        elif t in ("output_text", "text") or (t and "output_text" in t):
            text = get_value(item, "text", "")
            if text:
                content_q.put_nowait(text)

        # tool call
        elif t in ("tool_call", "function_call", "function"):
            handle_tool_item(item)

    async def runner():
        streaming = hasattr(resp, "__aiter__")
        try:
            if streaming:
                async for event in resp:
                    handle_stream_event(event)
            # non-streaming
            else:
                outputs = get_value(resp, "output", []) or []
                for item in outputs:
                    handle_non_stream_item(item)

        finally:
            # close streams
            await reasoning_q.put(None)
            await content_q.put(None)
            await tool_q.put(None)
            if streaming and conn is not None:
                # Some providers only send finished tools, others also send argument deltas.
                finished = 0
                if not completed:
                    finished = sum(
                        len(call.name.encode()) + len(orjson.dumps(call.arguments)) for call in tool_calls.values()
                    )
                record_model_usage(
                    conn, stream_response,
                    interrupted_request=None if completed else request,
                    output_bytes=text_bytes + max(argument_bytes, finished),
                )

    task = asyncio.create_task(runner())

    return task, reasoning_q, content_q, tool_q

@asynccontextmanager
async def llm_request(conn: AiConnectionManager, *args, **kwargs):
    """
    Send request to LLM and retrieves parsed results. We expose task so it's cancellable.
    """
    resp = await conn.make_completion(*args, **kwargs)
    task, a_reasoning, a_content, a_tool_calls = await parse_responses_output(resp, conn=conn, request=kwargs)
    try:
        yield task, a_reasoning, a_content, a_tool_calls
    finally:
        if not task.done():
            # A second cancellation could interrupt the stream's cleanup.
            if not task.cancelling():
                task.cancel()
            await asyncio.wait([task])
        if not task.cancelled():
            task.result()  # Propagate parser errors even when the consumer stopped early.
