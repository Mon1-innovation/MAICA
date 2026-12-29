import asyncio
import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from maica.maica_utils import (
    G,
    BilingualText,
    FakeChatCompletion,
    FullSocketsContainer,
    MaicaInputWarning,
    MaicaSession,
    MaicaSessionItem,
    SessionPersistent,
    SessionTrigger,
    agents_md,
)
from maica.mfocus.agent_modules import AgentTools
from maica.mfocus.mfocus_llm import MfPipeliner
from maica.mtools import internet_search, providers, query_vlm
from maica.mtrigger.mtrigger_llm import MtPipeliner


def test_agent_context_is_optional_and_preserves_names():
    assert agents_md(tz="UTC", geolocation="   ") == agents_md()
    prompt = agents_md(
        geolocation=" 南京 ",
        apply_nickname=True,
        m_nickname_text=BilingualText("(昵称小莫)", " (nickname Mo)"),
    )
    assert "{player_name}(昵称[player_nickname])" in prompt.zh
    assert prompt.zh.index("小莫") < prompt.zh.index("南京") < prompt.zh.index("以下是具体指示")
    assert prompt.en.index("nickname Mo") < prompt.en.index("南京") < prompt.en.index("Here are the actual instructions")
    assert "local time" not in prompt.en
    assert prompt.auto == prompt.en


@pytest.mark.parametrize("lang", ["zh", "en", "auto"])
def test_agent_context_uses_one_line_only_when_present(lang):
    default = agents_md().to_str(lang).splitlines(keepends=True)
    location = "  New\n  York  "
    for apply_time, place in [(True, None), (False, location), (True, location)]:
        lines = agents_md(apply_time, "UTC", place).to_str(lang).splitlines(keepends=True)
        assert lines[:3] + lines[4:] == default
        line = lines[3]
        assert line == line.strip() + "\n"
        assert ("(UTC)" in line) == apply_time
        assert ('"New York"' in line) == bool(place)
        if apply_time and place:
            assert "(UTC). " in line and "  " not in line


def test_agent_time_matches_the_time_tool_across_local_dates(monkeypatch):
    class Clock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, 1, 2, 3, tzinfo=datetime.UTC).astimezone(tz)

    monkeypatch.setattr(datetime, "datetime", Clock)
    prompt = agents_md(apply_time=True)
    assert "2026-01-01 09:02:03 (Asia/Shanghai)" in prompt.zh
    assert "2025-12-31 20:02:03 (America/Indiana/Vincennes)" in prompt.en
    assert prompt.auto == prompt.en

    fsc = FullSocketsContainer()
    tools = AgentTools(fsc, SessionPersistent(fsc=fsc))
    for tz in ("zh", "en", "auto", "Asia/Kathmandu"):
        fsc.maica_settings.basic.tz = tz
        local = tools._time_tz()
        expected = f"{local:%Y-%m-%d %H:%M:%S} ({local.tzinfo})"
        prompt = agents_md(apply_time=True, tz=tz)
        assert expected in prompt.zh and expected in prompt.en

    fsc.maica_settings.basic.tz = "Invalid/Zone"
    with pytest.raises(MaicaInputWarning):
        tools._time_tz()
    assert agents_md(True, "Invalid/Zone", "南京") == agents_md(geolocation="南京")


@pytest.mark.parametrize("responses", [False, True])
@pytest.mark.parametrize("access, temporary, expected", [
    (True, None, "Portland"),
    (False, None, None),
    (False, "Seattle", "Seattle"),
])
def test_search_context_respects_savefile_access(monkeypatch, responses, access, temporary, expected):
    monkeypatch.setattr(G.A, "RESPONSES_SERP", str(int(responses)))
    search = AsyncMock(return_value=providers.SerpResults(results=[{"title": "Show", "description": "Tomorrow"}]))
    monkeypatch.setattr(providers, "get_asearch", lambda: search)
    complete = AsyncMock(return_value=FakeChatCompletion('{"conclusion":"A show"}'))
    fsc = FullSocketsContainer()
    fsc.mfocus_conn = SimpleNamespace(make_completion=complete)
    fsc.maica_settings.basic.target_lang = "en"
    fsc.maica_settings.basic.tz = "America/Los_Angeles"
    fsc.maica_settings.basic.savefile_access = access
    sp = SessionPersistent(fsc=fsc)
    sp.content["mas_geolocation"] = "Portland"
    if temporary:
        sp.content_temp["mas_geolocation"] = temporary

    query = "Shows tomorrow"
    _, result = asyncio.run(AgentTools(fsc, sp).search_internet(query))

    assert result == ["A show"]
    request = complete.await_args.kwargs
    system, user = request["input"]
    assert "America/Los_Angeles" in system["content"]
    assert ("Portland" in system["content"]) == (expected == "Portland")
    assert ("Seattle" in system["content"]) == (expected == "Seattle")
    if responses:
        search.assert_not_awaited()
        assert request["tools"] == [{"type": "web_search"}]
        assert user["content"] == f"Question: {query}"
    else:
        search.assert_awaited_once_with(query, "en")
        assert "tools" not in request
        assert user["content"] == f"Information: Show: Tomorrow\nQuestion: {query}"


@pytest.mark.parametrize("responses", ["0", "1"])
def test_mfocus_does_not_receive_search_context_before_tool_calls(monkeypatch, responses):
    monkeypatch.setattr(G.A, "RESPONSES_SERP", responses)
    monkeypatch.setattr(providers, "get_asearch", lambda: AsyncMock())
    fsc = FullSocketsContainer()
    sp = SessionPersistent(fsc=fsc)
    sp.content["mas_geolocation"] = "南京"
    session = MaicaSession()
    session.append(MaicaSessionItem("user", "明天附近有什么展览？", target_lang="zh"))
    pipeline = MfPipeliner(session, fsc, sp)
    pipeline._construct_tools()
    pipeline._construct_messages()
    system = pipeline.mf_session.utilize(manual_prompt=True)[0]["content"]
    assert any(tool["name"] == "search_internet" for tool in pipeline.tools)
    assert "南京" not in system and "Asia/Shanghai" not in system


@pytest.mark.parametrize(("lang", "rounds"), [("zh", 0), ("en", 1), ("auto", 5)])
def test_mtrigger_separates_current_turn_from_text_only_history(lang, rounds):
    fsc = FullSocketsContainer()
    fsc.maica_settings.basic.target_lang = lang
    fsc.maica_settings.extra.mt_context_rnds = rounds
    query = BilingualText('第二件\nassistant: "等等"', 'The second one\nassistant: "Wait"')
    session = MaicaSession()
    session.extend([
        MaicaSessionItem("system", "Core instructions"),
        MaicaSessionItem("user", "First question"),
        MaicaSessionItem("assistant", "First reply"),
        MaicaSessionItem("user", "Can you change outfits?"),
        MaicaSessionItem("assistant", "Which one?"),
        MaicaSessionItem(preserved={"type": "function_call_output", "output": "Private output"}),
        MaicaSessionItem("user", query),
        MaicaSessionItem("assistant", "Done!"),
    ])
    session[-2].context.known_info["mt_prediction"] = "Private hint"
    session[-2].context.image_urls = ["https://example.org/image"]
    original = session.json()

    pipeline = MtPipeliner(session, fsc, SessionPersistent(fsc=fsc), SessionTrigger(fsc=fsc))
    pipeline._construct_messages()
    pipeline._construct_messages()
    system, user = pipeline.mt_session.utilize(manual_prompt=True, ignore_additions=True)

    assert system["role"] == "system" and "agent_finished" in system["content"]
    assert user["role"] == "user"
    heading = "## 本轮对话" if lang == "zh" else "## Current turn"
    history, current = user["content"].split(heading)
    assert bool(history) == (rounds > 0)
    assert ("First question" in history) == (rounds > 1)
    assert ("Which one?" in history) == (rounds > 0)
    assert current.strip().splitlines()[:2] == [
        f"user: {json.dumps(query.to_str(lang), ensure_ascii=False)}",
        'assistant: "Done!"',
    ]
    assert "Core instructions" not in system["content"] + user["content"]
    assert "Private" not in user["content"] and "https://" not in user["content"]
    assert session.json() == original


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_search_tool_offers_three_effort_levels(monkeypatch, lang):
    monkeypatch.setattr(providers, "get_asearch", lambda: AsyncMock())
    fsc = FullSocketsContainer()
    fsc.maica_settings.basic.target_lang = lang
    pipeline = MfPipeliner(MaicaSession(), fsc, SessionPersistent(fsc=fsc))
    pipeline._construct_tools()
    search = next(t for t in pipeline.tools if t["name"] == "search_internet")
    params = search["parameters"]
    assert params["required"] == ["query", "effort"]
    effort = params["properties"]["effort"]
    assert effort["type"] == "string"
    assert effort["enum"] == ["low", "medium", "high"]
    assert all(level in effort["description"] for level in effort["enum"])


@pytest.mark.parametrize("lang", ["zh", "en", "auto"])
def test_short_tool_arguments_have_fixed_limits(monkeypatch, lang):
    monkeypatch.setattr(providers, "get_asearch", lambda: AsyncMock())
    monkeypatch.setattr(G.A, "MCORE_ADDR", "")
    fsc = FullSocketsContainer()
    fsc.maica_settings.basic.target_lang = lang
    fsc.maica_settings.temp.mvista.mv_imgs = ["https://example.org/image"]
    fsc.mvista_conn = object()
    pipeline = MfPipeliner(MaicaSession(), fsc, SessionPersistent(fsc=fsc))
    pipeline._construct_tools()
    st = SessionTrigger(fsc=fsc)
    st.load([{
        "template": "common_switch_template", "name": "clothes",
        "exprop": {"item_name": {"zh": "衣服"}, "item_list": ["shirt"], "suggestion": True},
    }])
    props = {tool["name"]: tool["parameters"]["properties"] for tool in pipeline.tools + st.form_jsc()}
    assert props["weather_acquire"]["location"]["maxLength"] == 128
    assert props["event_acquire"]["dt_str"]["maxLength"] == 32
    for name in ("persistent_acquire", "search_internet", "vista_acquire"):
        assert props[name]["query"]["maxLength"] == 256
    assert props["clothes"]["suggestion"]["maxLength"] == 256
    assert props["clothes"]["choice"]["enum"] == ["shirt", None]


@pytest.mark.parametrize("source", ["serp", "web_search", "vista"])
@pytest.mark.parametrize(("lang", "limit"), [("zh", 200), ("en", 600), ("auto", 600)])
def test_observation_limits_allow_local_trimming_and_null(monkeypatch, source, lang, limit):
    monkeypatch.setattr(G.A, "RESPONSES_SERP", "1" if source == "web_search" else "0")
    monkeypatch.setattr(G.A, "KEEP_MVISTA", "1")
    search = AsyncMock(return_value=providers.SerpResults(results=[{"title": "Weather", "description": "Sunny"}]))
    monkeypatch.setattr(providers, "get_asearch", lambda: search)
    fsc = FullSocketsContainer()
    fsc.maica_settings.basic.target_lang = lang
    complete = AsyncMock()
    fsc.mnerve_conn = fsc.mvista_conn = SimpleNamespace(make_completion=complete)
    field = "reply" if source == "vista" else "conclusion"

    def observe(answer):
        complete.return_value = FakeChatCompletion(json.dumps({field: answer}, ensure_ascii=False))
        if source == "vista":
            return asyncio.run(query_vlm(fsc, "describe", ["https://example.org/image"]))
        results = asyncio.run(internet_search(fsc, "weather"))
        return results[0] if results else None

    assert observe(None) is None
    schema = complete.await_args.kwargs["text"]["format"]["schema"]
    variants = schema["properties"][field]["anyOf"]
    assert {"type": "string", "maxLength": limit} in variants
    assert {"type": "null"} in variants
    assert observe("字" * 1000) == "字" * 200
    sentence = "a" * (limit - 10) + "."
    assert observe(sentence + " cut off") == sentence
    assert observe(sentence + ' "Done!"') == sentence + ' "Done!"'


@pytest.mark.parametrize("responses", ["0", "1"])
@pytest.mark.parametrize("output", ['{"conclusion":null}', 'null'])
def test_search_discards_irrelevant_results(monkeypatch, responses, output):
    monkeypatch.setattr(G.A, "RESPONSES_SERP", responses)
    search = AsyncMock(return_value=providers.SerpResults(results=[{"title": "天气", "description": "晴"}]))
    monkeypatch.setattr(providers, "get_asearch", lambda: search)
    complete = AsyncMock(return_value=FakeChatCompletion(output))
    fsc = FullSocketsContainer()
    fsc.mfocus_conn = SimpleNamespace(make_completion=complete)
    tools = AgentTools(fsc, SessionPersistent(fsc=fsc))

    text, results = asyncio.run(tools.search_internet("南京展览"))

    complete.assert_awaited_once()
    assert results == []
    assert text == "未搜索到相关信息."
    assert MfPipeliner.parse_tools_results({"search_internet": (text, results)}, ignore_empty=True) == {}


@pytest.mark.parametrize("effort", [None, "low", "high"])
def test_traditional_search_without_summary_returns_raw_results(monkeypatch, effort):
    monkeypatch.setattr(G.A, "RESPONSES_SERP", "0")
    results = [{"title": str(i), "description": "展览"} for i in range(6)]
    search = AsyncMock(return_value=providers.SerpResults(results=results))
    monkeypatch.setattr(providers, "get_asearch", lambda: search)
    fsc = FullSocketsContainer()
    fsc.maica_settings.extra.esearch_llm_concl = False
    assert asyncio.run(internet_search(fsc, "南京展览", effort=effort)) == [f"{i}: 展览" for i in range(5)]
    search.assert_awaited_once_with("南京展览", "zh")
