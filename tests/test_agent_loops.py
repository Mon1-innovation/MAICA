import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from maica.maica_utils import FullSocketsContainer, MaicaSession, MaicaSessionItem, SessionTrigger
from maica.mfocus.agent_modules import AgentTools
from maica.mfocus.mfocus_llm import MF_PARALLEL_TOOLS_LIM, MfPipeliner
from maica.mtrigger.mtrigger_llm import MT_PARALLEL_TOOLS_LIM, MtPipeliner


TOOL_LIMITS = [("mfocus", MF_PARALLEL_TOOLS_LIM), ("mtrigger", MT_PARALLEL_TOOLS_LIM)]


def message(text):
    return {"type": "message", "content": [{"type": "output_text", "text": text}]}


def tool_call(name, arguments="{}", *, call_id=None):
    return {
        "type": "function_call", "status": "completed", "call_id": call_id or f"call-{name}",
        "name": name, "arguments": arguments,
    }


def make_pipeline(kind, replies, monkeypatch, *, disable_loop=False):
    requests, events = [], []

    async def make_completion(**kwargs):
        requests.append(deepcopy(kwargs))
        reply = replies[min(len(requests) - 1, len(replies) - 1)]
        if kwargs.get("stream"):
            async def stream():
                if isinstance(reply, Exception):
                    raise reply
                for item in reply:
                    if item["type"] == "message":
                        for part in item["content"]:
                            if part["type"] == "output_text":
                                yield {"type": "response.output_text.delta", "delta": part["text"]}
                    yield {"type": "response.output_item.done", "item": item}
                yield {"type": "response.completed", "response": {"output": reply}}
            return stream()
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(output=reply)

    async def messenger(*args, **kwargs):
        events.append(args)

    fsc = FullSocketsContainer()
    fsc.maica_settings.basic.target_lang = "en"
    fsc.maica_settings.extra.mf_disable_loop = disable_loop
    fsc.maica_settings.extra.mt_disable_loop = disable_loop
    fsc.maica_settings.extra.mf_llm_concl = True
    fsc.mfocus_conn = SimpleNamespace(default_reasoning=True, make_completion=make_completion)
    monkeypatch.setattr(fsc.rsc, "messenger", messenger)

    session = MaicaSession()
    session.append(MaicaSessionItem("user", "Hello", target_lang="en"))
    if kind == "mfocus":
        async def time_acquire(self, **kwargs):
            return "It is 09:00.", True
        monkeypatch.setattr(AgentTools, "time_acquire", time_acquire)
        pipeline = MfPipeliner(session, fsc, SimpleNamespace())
    else:
        session.append(MaicaSessionItem("assistant", "Hello!", target_lang="en"))
        trigger = {
            "type": "function", "name": "test_action", "description": "Test action",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        }
        st = SimpleNamespace(form_jsc=lambda _: [trigger])
        pipeline = MtPipeliner(session, fsc, SimpleNamespace(affection=50), st)
    return pipeline, requests, events


@pytest.mark.parametrize(("lang", "limit"), [("zh", 300), ("en", 900), ("auto", 900)])
def test_mfocus_guidance_uses_the_declared_limit_and_drops_an_incomplete_tail(monkeypatch, lang, limit):
    summary = "a" * (limit - 20) + "."
    reply = tool_call("conclude_information", {"conclusion": summary + " unfinished thought"})
    pipeline, requests, _ = make_pipeline("mfocus", [[reply]], monkeypatch)
    pipeline.fsc.maica_settings.basic.target_lang = lang

    guidance, _ = asyncio.run(pipeline.run_mf_pipeline())

    tool = next(t for t in requests[0]["tools"] if t["name"] == "conclude_information")
    assert tool["parameters"]["properties"]["conclusion"]["maxLength"] == limit
    assert guidance == summary


@pytest.mark.parametrize(("lang", "limit"), [("zh", 180), ("en", 512), ("auto", 512)])
def test_memory_trigger_checks_and_sends_the_same_trimmed_item(monkeypatch, lang, limit):
    item = "a" * (limit - 8) + "."
    reply = tool_call("write_memory", {"memory_item": item + " We met"})
    pipeline, requests, events = make_pipeline("mtrigger", [[reply]], monkeypatch, disable_loop=True)
    pipeline.fsc.maica_settings.basic.target_lang = lang
    pipeline.st = SessionTrigger(fsc=pipeline.fsc)
    pipeline.st.load([{"template": "memory_writeback_template", "name": "write_memory"}])
    pipeline._memory_undupl = AsyncMock(return_value=True)

    asyncio.run(pipeline.run_mt_pipeline())

    tool = next(t for t in requests[0]["tools"] if t["name"] == "write_memory")
    assert tool["parameters"]["properties"]["memory_item"]["maxLength"] == limit
    pipeline._memory_undupl.assert_awaited_once_with(item)
    sent = [event[1] for event in events if event[0] == "maica_mtrigger_trigger"]
    assert sent == [{"name": "write_memory", "arguments": {"memory_item": item}}]


@pytest.mark.parametrize("kind", ["mfocus", "mtrigger"])
@pytest.mark.parametrize("output", [
    [],
    [message("No tools are needed.")],
    [{"type": "reasoning", "summary": [{"type": "summary_text", "text": "Nothing to do."}]}],
])
def test_agents_stop_after_no_tool_calls(kind, output, monkeypatch):
    pipeline, requests, events = make_pipeline(kind, [output], monkeypatch)

    asyncio.run(pipeline._query_response())

    assert len(requests) == 1
    assert "no_tool_calls" in events[-1][1]


@pytest.mark.parametrize("kind", ["mfocus", "mtrigger"])
@pytest.mark.parametrize("disable_loop", [False, True])
@pytest.mark.parametrize("finish_with_tool", [False, True])
def test_agents_preserve_tool_results_and_termination(kind, disable_loop, finish_with_tool, monkeypatch):
    action = "time_acquire" if kind == "mfocus" else "test_action"
    ending = [tool_call("conclude_information", '{"conclusion":null}')] if kind == "mfocus" else [
        tool_call("agent_finished")
    ]
    replies = [[tool_call(action)], ending if finish_with_tool else [message("Finished.")]]
    pipeline, requests, events = make_pipeline(kind, replies, monkeypatch, disable_loop=disable_loop)

    if kind == "mfocus":
        guidance, results = asyncio.run(pipeline.run_mf_pipeline())
        assert guidance == ""
        assert results == {"time_acquire": "It is 09:00."}
    else:
        asyncio.run(pipeline.run_mt_pipeline())
        actions = [event for event in events if event[0] == "maica_mtrigger_trigger"]
        assert len(actions) == 1
        assert actions[0][1] == {"name": "test_action", "arguments": {}}

    assert len(requests) == (1 if disable_loop else 2)
    if not disable_loop:
        assert any(item.get("type") == "function_call_output" for item in requests[1]["input"])
        assert ("stopping_tool" if finish_with_tool else "no_tool_calls") in events[-1][1]


@pytest.mark.parametrize("kind, limit", TOOL_LIMITS)
@pytest.mark.parametrize("duplicate", [False, True])
def test_agents_truncate_parallel_calls_per_round(kind, limit, duplicate, monkeypatch):
    action = "time_acquire" if kind == "mfocus" else "test_action"
    if duplicate:
        arguments = [{"a": 1, "b": 2}, {"b": 2, "a": 1}, {"value": 3}]
        accepted = 1
    else:
        arguments = [{"value": i % 2} for i in range(limit + 2)]
        accepted = limit
    calls = [tool_call(action, args, call_id=f"call-{i}") for i, args in enumerate(arguments)]
    # The last accepted call can be repeated in a new round.
    next_call = tool_call(action, arguments[accepted - 1], call_id="next")
    pipeline, requests, events = make_pipeline(kind, [calls, [next_call], []], monkeypatch)

    asyncio.run(pipeline._query_response())

    assert len(requests) == 3
    expected_ids = [call["call_id"] for call in calls[:accepted]] + ["next"]
    for item_type in ("function_call", "function_call_output"):
        assert [item["call_id"] for item in requests[2]["input"] if item.get("type") == item_type] == expected_ids
    if kind == "mtrigger":
        assert [event[1]["arguments"] for event in events if event[0] == "maica_mtrigger_trigger"] == (
            arguments[:accepted] + [next_call["arguments"]]
        )


@pytest.mark.parametrize("kind, limit", TOOL_LIMITS)
@pytest.mark.parametrize("duplicate", [False, True])
def test_agents_cancel_truncated_stream_before_tools_finish(kind, limit, duplicate, monkeypatch):
    action = "time_acquire" if kind == "mfocus" else "test_action"
    pipeline, _, events = make_pipeline(kind, [], monkeypatch, disable_loop=True)
    cancelled = asyncio.Event()

    async def stream():
        for i in range(2 if duplicate else limit + 1):
            args = {} if duplicate else {"value": i}
            call = tool_call(action, args, call_id=f"call-{i}")
            yield {"type": "response.output_item.done", "item": call}
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def make_completion(**kwargs):
        assert kwargs["stream"] is True
        return stream()

    async def messenger(*args, **kwargs):
        # Waiting for tools before cancelling the stream would deadlock here.
        if args[0].endswith("_tool_call"):
            await cancelled.wait()
        events.append(args)

    pipeline.fsc.mfocus_conn.make_completion = make_completion
    monkeypatch.setattr(pipeline.fsc.rsc, "messenger", messenger)
    asyncio.run(asyncio.wait_for(pipeline._query_response(), timeout=2))

    result_event = "maica_mfocus_tool_resp" if kind == "mfocus" else "maica_mtrigger_trigger"
    assert sum(event[0] == result_event for event in events) == (1 if duplicate else limit)
    assert events[-1][0].endswith("_tool_fin")


@pytest.mark.parametrize("kind, limit", TOOL_LIMITS)
def test_agents_accept_stopping_tool_at_parallel_limit(kind, limit, monkeypatch):
    action = "time_acquire" if kind == "mfocus" else "test_action"
    calls = [tool_call(action, {"value": i}, call_id=f"call-{i}") for i in range(limit - 2)]
    # Different tools with the same empty arguments are distinct calls.
    if limit > 1:
        calls.append(tool_call(action))
    calls.append(tool_call("agent_finished"))
    pipeline, requests, events = make_pipeline(kind, [calls], monkeypatch, disable_loop=True)

    asyncio.run(pipeline._query_response())

    assert len(requests) == 1
    assert "stopping_tool" in events[-1][1]


@pytest.mark.parametrize("kind", ["mfocus", "mtrigger"])
@pytest.mark.parametrize("invalid_arguments", [False, True])
def test_agents_propagate_response_errors(kind, invalid_arguments, monkeypatch):
    reply = [tool_call("agent_finished", "{")] if invalid_arguments else RuntimeError("response failed")
    pipeline, requests, events = make_pipeline(kind, [reply], monkeypatch)

    with pytest.raises(ValueError if invalid_arguments else RuntimeError):
        asyncio.run(pipeline._query_response())

    assert len(requests) == 1
    assert not any(event[0].endswith("_tool_fin") for event in events)
