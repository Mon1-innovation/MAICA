import asyncio
from types import SimpleNamespace

from maica.maica_utils import FakeChatCompletion, StreamBuffer, aiter_list_nowait
from maica.maica_utils.llm_utils import llm_request, parse_responses_output


async def collect(iterator):
    return [item async for item in iterator]


def test_aiter_list_nowait_does_not_wait_for_future_items() -> None:
    async def scenario() -> None:
        stream = StreamBuffer()
        stream.put_nowait("ready")

        assert aiter_list_nowait(stream) == ["ready"]
        assert aiter_list_nowait(stream) == []

        stream.put_nowait("later")
        assert await anext(stream) == "later"

    asyncio.run(scenario())


def test_non_streaming_fake_response_yields_nested_text() -> None:
    async def scenario() -> None:
        task, _, content, _ = await parse_responses_output(FakeChatCompletion("hello"))
        assert await collect(content) == ["hello"]
        await task

    asyncio.run(scenario())


def test_non_streaming_message_and_tool_call_are_parsed() -> None:
    async def scenario() -> None:
        response = SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="message",
                    content=[SimpleNamespace(type="output_text", text="answer")],
                ),
                SimpleNamespace(
                    type="function_call",
                    status="completed",
                    call_id="call-1",
                    name="weather",
                    arguments='{"city":"Wuhan"}',
                ),
            ]
        )
        task, _, content, tools = await parse_responses_output(response)
        assert await collect(content) == ["answer"]
        parsed_tools = await collect(tools)
        assert parsed_tools[0].name == "weather"
        assert parsed_tools[0].arguments == {"city": "Wuhan"}
        await task

    asyncio.run(scenario())


def test_function_argument_deltas_are_not_emitted_as_content() -> None:
    class Stream:
        async def __aiter__(self):
            yield SimpleNamespace(type="response.function_call_arguments.delta", delta='{"x":')
            yield SimpleNamespace(type="response.output_text.delta", delta="visible")

    async def scenario() -> None:
        task, _, content, _ = await parse_responses_output(Stream())
        assert await collect(content) == ["visible"]
        await task

    asyncio.run(scenario())


def test_streaming_uses_text_deltas_and_completed_tools_only() -> None:
    completed_tool = SimpleNamespace(
        type="function_call",
        status="completed",
        call_id="call-1",
        name="weather",
        arguments='{"city":"Wuhan"}',
    )
    completed_message = SimpleNamespace(
        type="message",
        content=[SimpleNamespace(type="output_text", text="Hello world")],
    )
    completed_reasoning = SimpleNamespace(
        type="reasoning",
        summary=[SimpleNamespace(type="summary_text", text="Think twice")],
    )

    class Stream:
        async def __aiter__(self):
            yield SimpleNamespace(type="response.output_text.delta", delta="Hello ")
            yield SimpleNamespace(type="response.output_text.delta", delta="world")
            yield SimpleNamespace(type="response.output_text.done", text="Hello world")
            yield SimpleNamespace(
                type="response.content_part.done",
                part=SimpleNamespace(type="output_text", text="Hello world"),
            )
            yield SimpleNamespace(
                type="response.reasoning_summary_text.delta",
                delta="Think ",
            )
            yield SimpleNamespace(
                type="response.reasoning_summary_text.delta",
                delta="twice",
            )
            yield SimpleNamespace(
                type="response.reasoning_summary_text.done",
                text="Think twice",
            )
            yield SimpleNamespace(
                type="response.output_item.added",
                item=SimpleNamespace(
                    type="function_call",
                    status="in_progress",
                    call_id="call-1",
                    name="weather",
                    arguments="",
                ),
            )
            yield SimpleNamespace(
                type="response.output_item.done",
                item=completed_message,
            )
            yield SimpleNamespace(
                type="response.output_item.done",
                item=completed_reasoning,
            )
            yield SimpleNamespace(
                type="response.output_item.done",
                item=completed_tool,
            )
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(
                    output=[completed_message, completed_reasoning, completed_tool],
                ),
            )

    async def scenario() -> None:
        task, reasoning, content, tools = await parse_responses_output(Stream())

        assert await collect(content) == ["Hello ", "world"]
        assert await collect(reasoning) == ["Think ", "twice"]
        parsed_tools = await collect(tools)
        assert len(parsed_tools) == 1
        assert parsed_tools[0].call_id == "call-1"
        assert parsed_tools[0].arguments == {"city": "Wuhan"}
        await task

    asyncio.run(scenario())


def test_llm_request_cancels_parser_when_consumer_exits_early() -> None:
    class HangingStream:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.closing = asyncio.Event()
            self.closed = asyncio.Event()

        async def __aiter__(self):
            self.started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.closing.set()
                await asyncio.sleep(0)
                self.closed.set()
            if False:
                yield None

    async def scenario(cancel_in_consumer: bool) -> None:
        stream = HangingStream()

        class Connection:
            async def make_completion(self, **_kwargs):
                return stream

        async with llm_request(Connection(), stream=True) as (task, *_):
            await stream.started.wait()
            if cancel_in_consumer:
                task.cancel()
                await stream.closing.wait()

        assert task.cancelled()
        assert stream.closed.is_set()

    asyncio.run(scenario(cancel_in_consumer=False))
    asyncio.run(scenario(cancel_in_consumer=True))
