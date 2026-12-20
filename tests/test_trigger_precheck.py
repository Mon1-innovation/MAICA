import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from maica.maica_utils import (
    G,
    FakeChatCompletion,
    FullSocketsContainer,
    MaicaSession,
    MaicaSessionItem,
    SessionPersistent,
    SessionTrigger,
)
from maica.mfocus import pre_core_pipelines
from maica.mfocus.mfocus_llm import MfPipeliner
from maica.mtrigger.mtrigger_llm import MtPipeliner


LEAVE = {
    "template": "customized",
    "name": "leave",
    "exprop": {"item_name": {"zh": "帮助玩家离开游戏", "en": "help player quit game"}},
}
INTERNAL = [
    {"template": "common_affection_template", "name": "alter_affection"},
    {"template": "memory_writeback_template", "name": "write_memory"},
]


def switch(items):
    return {
        "template": "common_switch_template",
        "name": "accessory",
        "exprop": {"item_name": {"zh": "佩戴或取下饰品", "en": "wear or remove accessories"}, "item_list": items},
    }


def make_trigger(tools, requested=True, operation="leave", lang="zh"):
    fsc = FullSocketsContainer()
    fsc.maica_settings.basic.target_lang = lang
    fsc.maica_settings.basic.enable_mf = False
    fsc.maica_settings.extra.mf_const_tools = 0
    response = FakeChatCompletion(json.dumps({"requested": requested, "operation": operation}))
    complete = AsyncMock(return_value=response)
    fsc.mnerve_conn = SimpleNamespace(make_completion=complete)
    st = SessionTrigger(fsc=fsc)
    st.load(tools)
    return st, complete


@pytest.mark.parametrize("lang", ["zh", "en", "auto"])
def test_precheck_selects_names_and_keeps_internal_tools_for_mtrigger(lang):
    meter = {
        "template": "common_meter_template",
        "name": "set-distance",
        "exprop": {"item_name": {"zh": "距离", "en": "distance"}, "value_limits": [0, 2.5]},
    }
    st, complete = make_trigger([*INTERNAL, LEAVE, meter], lang=lang)
    query = "我想睡觉了, 你能帮我关一下游戏吗? 晚安莫莫~" if lang == "zh" else "Could you close the game? Good night!"
    assert asyncio.run(st.predict_trigger(query)) == (True, "leave")
    request = complete.await_args.kwargs
    system, user = request["input"]
    assert user == {"role": "user", "content": query}
    prompt = system["content"]
    assert ("- `leave` 帮助玩家离开游戏" if lang == "zh" else "- `leave` help player quit game") in prompt
    assert "`set-distance`" in prompt and "[0.0, 2.5]" in prompt
    assert "write_memory" not in prompt and "alter_affection" not in prompt
    schema = request["text"]["format"]["schema"]
    assert schema["properties"]["operation"]["enum"] == ["leave", "set-distance", None]
    assert {t["name"] for t in st.form_jsc()} == {"alter_affection", "write_memory", "leave", "set-distance"}


@pytest.mark.parametrize("tools", [[], INTERNAL])
def test_no_selectable_tools_skips_precheck(tools):
    st, complete = make_trigger(tools)
    assert all(tool.to_descr() == (None, []) for tool in st._get_triggers())
    assert asyncio.run(st.predict_trigger("晚安")) == (False, None)
    complete.assert_not_awaited()


@pytest.mark.parametrize(("requested", "operation", "expected"), [
    (True, "leave", "你可以完成[player]的请求(帮助玩家离开游戏)"),
    (True, None, "[player]的请求可能无法完成"),
    (True, "unknown", "[player]的请求可能无法完成"),
    (True, "write_memory", "[player]的请求可能无法完成"),
    (False, "leave", None),
    (False, None, None),
])
def test_precheck_guidance_uses_validated_action_or_keeps_negative_hint(monkeypatch, requested, operation, expected):
    monkeypatch.setattr(G.A, "PROMPT_ZKP", "{known_info}")
    st, complete = make_trigger([LEAVE, *INTERNAL], requested, operation)
    session = MaicaSession()
    session.append(MaicaSessionItem("user", "能帮我关一下游戏吗?", target_lang="zh"))
    asyncio.run(pre_core_pipelines(session, st.fsc, SessionPersistent(fsc=st.fsc), st))
    complete.assert_awaited_once()
    if expected is None:
        assert "mt_prediction" not in session[-1].context.known_info
    else:
        assert expected in session.utilize()[0]["content"]


@pytest.mark.parametrize(("operation", "expected"), [
    ("leave", "你可以完成[player]的请求(帮助玩家离开游戏)"),
    (None, "[player]的请求可能无法完成"),
])
def test_mfocus_summary_keeps_precheck_guidance(monkeypatch, operation, expected):
    monkeypatch.setattr(G.A, "PROMPT_ZKP", "{known_info}")
    st, _ = make_trigger([LEAVE], operation=operation)
    settings = st.fsc.maica_settings
    settings.basic.enable_mf = True
    settings.extra.mf_llm_concl = True
    settings.extra.mf_disable_loop = False
    summary = "现在是半夜."
    monkeypatch.setattr(MfPipeliner, "run_mf_pipeline", AsyncMock(return_value=(summary, {})))
    session = MaicaSession()
    session.append(MaicaSessionItem("user", "能帮我关一下游戏吗?", target_lang="zh"))
    asyncio.run(pre_core_pipelines(session, st.fsc, SessionPersistent(fsc=st.fsc), st))
    for _ in range(2):
        prompt = session.utilize()[0]["content"]
        assert prompt.count(summary) == prompt.count(expected) == 1


def test_precheck_and_mtrigger_share_one_sample_per_request(monkeypatch):
    items = [f"wear|发带{i}" for i in range(87)]
    sample = Mock(side_effect=lambda values, count: values[-count:])
    monkeypatch.setattr("random.sample", sample)
    st, complete = make_trigger([switch(items), LEAVE])
    asyncio.run(st.predict_trigger("能帮我关游戏吗?"))
    prompt = complete.await_args.kwargs["input"][0]["content"]
    actions, choices = prompt.rsplit("\n\n", 1)
    assert "`accessory`" in actions and "`leave`" in actions
    assert "wear|" not in actions
    shown = choices.splitlines()[-1].removeprefix("- `accessory` ").split(", ")
    assert shown == items[-72:]

    mt = MtPipeliner(MaicaSession(), st.fsc, SessionPersistent(fsc=st.fsc), st)
    mt._construct_tools()
    actual = mt.tools[0]["parameters"]["properties"]["choice"]["enum"]
    assert actual == [*shown, None]
    sample.assert_called_once_with(items, 72)
    assert st.content[0]["exprop"]["item_list"] == items

    st.on_acquire()
    sample.side_effect = lambda values, count: values[:count]
    # MTrigger must still sample when precheck is disabled.
    assert st.form_jsc()[0]["parameters"]["properties"]["choice"]["enum"] == [*items[:72], None]
    assert sample.call_count == 2


@pytest.mark.parametrize(("lang", "items"), [
    ("zh", ["红, 蓝发带", "绿色发带"]),
    ("en", ["red, white and blue", "green"]),
    ("auto", ['wear|a"b', "wear|a\nb"]),
])
def test_precheck_preserves_choices_with_embedded_separators(lang, items):
    st, complete = make_trigger([switch(items)], operation="accessory", lang=lang)
    asyncio.run(st.predict_trigger("Select one"))
    prompt = complete.await_args.kwargs["input"][0]["content"]
    assert json.loads(prompt.rsplit("- `accessory` ", 1)[1]) == items
    assert st.form_jsc()[0]["parameters"]["properties"]["choice"]["enum"] == [*items, None]


def test_temporary_options_and_new_uploads_do_not_reuse_previous_choices():
    st, complete = make_trigger([switch(["旧发带"])], operation="accessory")
    st.form_jsc()
    st.content_temp = [switch(["临时发带"])]
    st.validate()
    assert asyncio.run(st.predict_trigger("戴上临时发带")) == (True, "accessory")
    prompt = complete.await_args.kwargs["input"][0]["content"]
    assert "临时发带" in prompt and "旧发带" not in prompt
    assert st.form_jsc()[0]["parameters"]["properties"]["choice"]["enum"] == ["临时发带", None]
    st.on_acquire()
    assert st.form_jsc()[0]["parameters"]["properties"]["choice"]["enum"] == ["旧发带", None]
    st.load([LEAVE])
    assert [t["name"] for t in st.form_jsc()] == ["leave"]
