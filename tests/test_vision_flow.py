import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from maica.maica_utils import (
    AiConnectionManager,
    G,
    MaicaInputWarning,
    MaicaSession,
    MaicaSessionItem,
    MaicaSettings,
    WsQueryConfig,
)
from maica.maica_ws import WsCoroutine
from maica.mfocus.agent_modules import AgentTools
from maica.mfocus.mfocus_llm import MfPipeliner
from maica.mtools.mvista.explain_image import query_vlm


IMAGE_URL = "https://images.example/picture.jpg"


def _configure_native_vision(monkeypatch) -> None:
    monkeypatch.setattr(G.A, "MCORE_ADDR", "https://models.example/v1")
    monkeypatch.setattr(G.A, "MVISTA_ADDR", "https://models.example/v1")
    monkeypatch.setattr(G.A, "MCORE_CHOICE", "vision-model")
    monkeypatch.setattr(G.A, "MVISTA_CHOICE", "vision-model")
    monkeypatch.setattr(G.A, "KEEP_MVISTA", "3")


def _make_worker():
    fsc = SimpleNamespace(
        maica_settings=MaicaSettings(),
        mvista_conn=None,
    )
    return WsCoroutine(fsc), fsc


def _expected_user_input(text: str) -> dict:
    return {
        "role": "user",
        "content": [
            {"type": "input_text", "text": text},
            {
                "type": "input_image",
                "image_url": IMAGE_URL,
                "detail": "auto",
            },
        ],
    }


def test_native_vision_binds_to_current_user_for_managed_session(monkeypatch) -> None:
    _configure_native_vision(monkeypatch)
    worker, _ = _make_worker()
    config = WsQueryConfig.model_validate({
        "type": "query",
        "chat_session": 0,
        "query": "describe",
        "vision": [IMAGE_URL],
    })
    session = MaicaSession(0)

    user_query, str_query = worker._prepare_user_query(session, config)

    assert user_query is session[-1]
    assert str_query == "describe"
    assert user_query.context.image_urls == [IMAGE_URL]
    assert session.utilize()[-1] == _expected_user_input("describe")


def test_native_vision_binds_after_session_minus_one_load(monkeypatch) -> None:
    _configure_native_vision(monkeypatch)
    worker, _ = _make_worker()
    config = WsQueryConfig.model_validate({
        "type": "query",
        "chat_session": -1,
        "query": [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "describe"},
        ],
        "vision": IMAGE_URL,
    })
    session = MaicaSession(-1)

    user_query, _ = worker._prepare_user_query(session, config)

    assert user_query is session[-1]
    assert user_query.context.image_urls == [IMAGE_URL]
    assert session.utilize()[-1] == _expected_user_input("describe")


@pytest.mark.parametrize(
    "query",
    [
        [
            {
                "role": "user",
                "content": "describe",
                "context": {"image_urls": [IMAGE_URL]},
            }
        ],
        [
            {
                "role": "misc",
                "preserved": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_image",
                            "image_url": IMAGE_URL,
                            "detail": "auto",
                        }
                    ],
                },
            }
        ],
        [
            {
                "role": "misc",
                "preserved": {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": IMAGE_URL},
                        }
                    ],
                },
            }
        ],
    ],
)
def test_session_minus_one_rejects_embedded_vision(query) -> None:
    with pytest.raises(
        MaicaInputWarning,
        match="top-level vision field",
    ):
        WsQueryConfig.model_validate({
            "type": "query",
            "chat_session": -1,
            "query": query,
        })


def test_disabled_dedicated_mvista_is_not_offered_to_mfocus(monkeypatch) -> None:
    monkeypatch.setattr(G.A, "MCORE_ADDR", "https://core.example/v1")
    monkeypatch.setattr(G.A, "MVISTA_ADDR", "")
    monkeypatch.setattr(G.A, "MCORE_CHOICE", "core-model")
    monkeypatch.setattr(G.A, "MVISTA_CHOICE", "")

    settings = MaicaSettings()
    settings.temp.mvista.mv_imgs = [IMAGE_URL]
    fsc = SimpleNamespace(maica_settings=settings, mvista_conn=None)
    pipeliner = object.__new__(MfPipeliner)
    pipeliner.fsc = fsc

    assert pipeliner._mfocus_impl_mvista is False
    fsc.mvista_conn = object()
    assert pipeliner._mfocus_impl_mvista is True


def test_dedicated_mvista_uses_responses_image_input(monkeypatch) -> None:
    class FakeConnection:
        request = None

        async def make_completion(self, **kwargs):
            self.request = kwargs
            return SimpleNamespace(output_text='{"reply":"observed"}')

    monkeypatch.setattr(G.A, "MCORE_ADDR", "https://core.example/v1")
    monkeypatch.setattr(G.A, "MVISTA_ADDR", "https://vision.example/v1")
    monkeypatch.setattr(G.A, "MCORE_CHOICE", "core-model")
    monkeypatch.setattr(G.A, "MVISTA_CHOICE", "vision-model")
    monkeypatch.setattr(G.A, "KEEP_MVISTA", "3")

    connection = FakeConnection()
    settings = MaicaSettings()
    settings.basic.target_lang = "en"
    fsc = SimpleNamespace(
        maica_settings=settings,
        mvista_conn=connection,
    )

    result = asyncio.run(query_vlm(fsc, "describe", [IMAGE_URL]))

    assert result == "observed"
    assert connection.request["input"][-1] == _expected_user_input("describe")


def test_native_vision_reaches_responses_client_payload(monkeypatch) -> None:
    class FakeResponses:
        request = None

        async def create(self, **kwargs):
            self.request = kwargs
            return SimpleNamespace()

    responses = FakeResponses()
    monkeypatch.setattr(G.A, "OPENAI_TIMEOUT", "0")
    connection = AiConnectionManager(
        api_key="key",
        base_url="https://models.example/v1",
        model="vision-model",
    )
    connection.model_actual = "vision-model"
    connection.client = SimpleNamespace(responses=responses)
    completion_input = [
        {"role": "system", "content": "system prompt"},
        _expected_user_input("describe"),
    ]

    asyncio.run(connection.make_completion(input=completion_input))

    assert responses.request["instructions"] == "system prompt"
    assert responses.request["input"] == [_expected_user_input("describe")]
    assert responses.request["model"] == "vision-model"


def test_native_vision_without_images_keeps_plain_text(monkeypatch) -> None:
    _configure_native_vision(monkeypatch)
    item = MaicaSessionItem("user", "hello")

    assert item.utilize() == {"role": "user", "content": "hello"}


@pytest.mark.parametrize("call_type", ["function_call", "tool_call", "function"])
def test_only_the_current_turn_keeps_images_during_tool_calls(monkeypatch, call_type) -> None:
    _configure_native_vision(monkeypatch)
    session = MaicaSession()
    session.extend([
        MaicaSessionItem("user", "describe", context={"image_urls": [IMAGE_URL]}),
        MaicaSessionItem(preserved={"type": call_type, "call_id": "c1"}),
        MaicaSessionItem(preserved={"type": "function_call_output", "call_id": "c1", "output": "ok"}),
    ])
    assert session.utilize()[1] == _expected_user_input("describe")
    assert session.utilize(text_only=True)[1]["content"] == "describe"

    session.append(MaicaSessionItem("assistant", "reply"))
    assert session.utilize()[1]["content"] == "describe"
    session.append(MaicaSessionItem("user", "next"))
    assert session.utilize(text_only=False)[1]["content"] == "describe"


def test_vision_count_follows_configured_limit(monkeypatch) -> None:
    _configure_native_vision(monkeypatch)
    monkeypatch.setattr(G.A, "KEEP_MVISTA", "4")
    worker, _ = _make_worker()
    urls = [f"https://images.example/{i}.jpg" for i in range(4)]
    query = {"type": "query", "chat_session": 0, "query": "describe"}
    config = WsQueryConfig.model_validate({**query, "vision": urls})
    session = MaicaSession()
    worker._prepare_user_query(session, config)

    assert [part["image_url"] for part in session.utilize()[-1]["content"][1:]] == urls
    with pytest.raises(MaicaInputWarning, match="At most 4 images"):
        WsQueryConfig.model_validate({**query, "vision": [*urls, IMAGE_URL]})


def test_bypassing_mfocus_only_disables_dedicated_vision(monkeypatch) -> None:
    _configure_native_vision(monkeypatch)
    worker, fsc = _make_worker()
    fsc.maica_settings.temp.common.bypass_mf = True
    config = WsQueryConfig.model_validate({
        "type": "query", "chat_session": 0, "query": "describe", "vision": IMAGE_URL,
    })
    item, _ = worker._prepare_user_query(MaicaSession(), config)
    assert item.context.image_urls == [IMAGE_URL]

    monkeypatch.setattr(G.A, "MVISTA_CHOICE", "dedicated")
    fsc.mvista_conn = object()
    item, _ = worker._prepare_user_query(MaicaSession(), config)
    assert item.context.image_urls == []
    assert fsc.maica_settings.temp.mvista.mv_imgs is None


@pytest.mark.parametrize("mode", ["native", "dedicated", "disabled"])
@pytest.mark.parametrize("vlm", ["0", "1"])
def test_mfocus_images_across_tool_rounds(monkeypatch, mode, vlm) -> None:
    _configure_native_vision(monkeypatch)
    monkeypatch.setattr(G.A, "MFOCUS_VLM", vlm)
    monkeypatch.setattr(G.A, "OPENAI_TIMEOUT", "0")
    monkeypatch.setattr(G.A, "PROMPT_EKP", "{known_info}")
    worker, fsc = _make_worker()
    fsc.maica_settings.basic.target_lang = "en"
    fsc.maica_settings.extra.mf_context_rnds = 1
    fsc.maica_settings.extra.mf_disable_loop = False
    fsc.messenger = AsyncMock()
    if mode == "dedicated":
        monkeypatch.setattr(G.A, "MVISTA_ADDR", "https://vision.example/v1")
        fsc.mvista_conn = SimpleNamespace(
            make_completion=AsyncMock(return_value=SimpleNamespace(output_text='{"reply":"a rose"}')),
        )
    elif mode == "disabled":
        monkeypatch.setattr(G.A, "MVISTA_ADDR", "")

    # Capture the arguments at responses.create, including the request after a tool call.
    tool_call = {
        "type": "function_call", "call_id": "call-1", "status": "completed",
        "name": "vista_acquire" if mode == "dedicated" else "time_acquire",
        "arguments": '{"query":"describe"}' if mode == "dedicated" else "{}",
    }
    create = AsyncMock(side_effect=[SimpleNamespace(output=[tool_call]), SimpleNamespace(output=[])])
    fsc.mfocus_conn = AiConnectionManager("key", "https://focus.example/v1")
    fsc.mfocus_conn.model_actual = "focus"
    fsc.mfocus_conn.client = SimpleNamespace(responses=SimpleNamespace(create=create))
    monkeypatch.setattr(AgentTools, "time_acquire", AsyncMock(return_value=("09:00", True)))

    session = MaicaSession()
    session.extend([
        MaicaSessionItem("user", "previous", context={"image_urls": ["https://images.example/old.jpg"]}),
        MaicaSessionItem("assistant", "ok"),
    ])
    config = WsQueryConfig.model_validate({
        "type": "query", "chat_session": 0, "query": "describe", "vision": IMAGE_URL,
    })
    user, _ = worker._prepare_user_query(session, config)
    assert user.context.image_urls == ([] if mode == "disabled" else [IMAGE_URL])
    user.context.known_info["test"] = "known fact"
    _, results = asyncio.run(MfPipeliner(session, fsc, SimpleNamespace()).run_mf_pipeline())

    plain = {"role": "user", "content": "describe"}
    expected = plain
    if mode == "native" and vlm == "1":
        expected = _expected_user_input("describe")
    elif mode == "dedicated":
        expected = {"role": "user", "content": "describe [Image]"}
        assert fsc.mvista_conn.make_completion.await_args.kwargs["input"][-1] == _expected_user_input("describe")
        assert "a rose" in results["vista_acquire"]

    assert create.await_count == 2
    for call in create.await_args_list:
        request = call.kwargs
        assert request["instructions"].count("known fact") == 1
        assert any(t["name"] == "vista_acquire" for t in request["tools"]) == (mode == "dedicated")
        assert request["input"][:3] == [
            {"role": "user", "content": "previous"}, {"role": "assistant", "content": "ok"}, expected,
        ]
    output = create.await_args.kwargs["input"][-1]
    assert output["type"] == "function_call_output"
    assert isinstance(output["output"], str)
    if mode == "dedicated":
        assert "a rose" in output["output"]
        assert IMAGE_URL not in output["output"]
    assert session.utilize(text_only=True)[-1] == plain
    assert session.utilize()[-1] == (_expected_user_input("describe") if mode == "native" else plain)


def test_vista_acquire_handles_null_observation(monkeypatch) -> None:
    _, fsc = _make_worker()
    fsc.maica_settings.temp.mvista.mv_imgs = [IMAGE_URL]
    monkeypatch.setattr("maica.mfocus.agent_modules.query_vlm", AsyncMock(return_value=None))
    text, observations = asyncio.run(AgentTools(fsc, SimpleNamespace()).vista_acquire())
    assert text == "没有图片与问题相关."
    assert not observations
