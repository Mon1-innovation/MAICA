import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from maica.maica_utils import FakeChatCompletion, FullSocketsContainer, MaicaInputWarning, SessionPersistent
from maica.mfocus.agent_modules import AgentTools


@pytest.fixture
def save():
    return SessionPersistent(fsc=FullSocketsContainer())


@pytest.mark.parametrize("lang", ["zh", "en", "auto"])
def test_empty_and_legacy_save_never_invent_holiday_history(save, lang):
    assert save.form_info("temp", lang) == set()
    assert save._conclude_basic_sf("pers", lang) == []
    for archive in (None, [], "{}", {"bad": {}}, {"2025": False}):
        save.content_temp = {
            "_mas_history_archives": archive,
            "_mas_d25_spent_d25": False,
            "_mas_player_bday_spent_time": None,
            "_mas_o31_tt_count": 0,
        }
        assert save.form_info("temp", lang) == set()
    save.content_temp = {"_mas_d25_spent_d25": True}
    recent = "莫妮卡与{player_name}最近一起过了圣诞节." if lang == "zh" else (
        "Monika and {player_name} have recently spent Christmas together."
    )
    assert save.form_info("temp", lang) == {recent}


@pytest.mark.parametrize(("key", "archive_key", "label"), [
    ("_mas_d25_spent_d25", "d25.actions.spent_d25", "圣诞节"),
    ("_mas_f14_spent_f14", "f14.actions.spent_f14", "情人节"),
    ("_mas_player_bday_spent_time", "player_bday.spent_time", "生日"),
    ("_mas_bday_said_happybday", "922.actions.said_happybday", "庆"),
])
def test_annual_history_survives_reset_and_empty_years(save, key, archive_key, label):
    history = {}
    save.content_temp = {"_mas_history_archives": history}
    assert save.form_info("temp") == set()
    save.content_temp[key] = False
    never, = save.form_info("temp")
    assert "还没有" in never and label in never

    history.update({"2021": {}, "2022": {archive_key: True}, "2023": {archive_key: False}})
    save.content_temp[key] = True
    facts = save.form_info("temp")
    assert len(facts) == 2 and all(label in fact for fact in facts)
    assert sum("最近" in fact for fact in facts) == 1
    count, = (fact for fact in facts if "2次" in fact)

    history["2024"] = {archive_key: True}
    for current in (False, None):
        save.content_temp[key] = current
        assert save.form_info("temp") == {count}
    del save.content_temp[key]
    assert save.form_info("temp") == {count}


def test_birthday_messages_keep_the_two_roles_distinct(save):
    save.content_temp = {
        "_mas_player_bday_spent_time": True,
        "_mas_bday_said_happybday": False,
        "_mas_history_archives": {},
    }
    assert save.form_info("temp") == {
        "莫妮卡最近给{player_name}庆祝了生日.",
        "莫妮卡给{player_name}庆祝过1次生日.",
        "{player_name}还没有给莫妮卡庆过生.",
    }
    save.content_temp.update(_mas_player_bday_spent_time=False, _mas_bday_said_happybday=True)
    assert save.form_info("temp", "en") == {
        "Monika hasn't celebrated {player_name}'s birthday yet.",
        "{player_name} has recently celebrated Monika's birthday.",
        "{player_name} has celebrated Monika's birthday once.",
    }


def test_new_year_counts_eve_and_day_once_per_period(save):
    save.content_temp = {
        "_mas_nye_spent_nye": True,
        "_mas_nye_spent_nyd": True,
        "_mas_history_archives": {
            "2021": {"nye.actions.spent_nye": True, "nye.actions.spent_nyd": True},
            "2022": {"nye.actions.spent_nye": True},
            "2023": {"nye.actions.spent_nyd": True},
            "2024": {"nye.actions.spent_nye": False, "nye.actions.spent_nyd": False},
        },
    }
    assert save.form_info("temp") == {
        "莫妮卡与{player_name}最近一起过了新年.",
        "莫妮卡与{player_name}一起过了4次新年.",
    }
    save.content_temp["_mas_nye_spent_nye"] = False
    assert any("4次" in fact for fact in save.form_info("temp"))
    save.content_temp["_mas_history_archives"] = {}
    del save.content_temp["_mas_nye_spent_nyd"]
    assert save.form_info("temp") == set()
    save.content_temp["_mas_nye_spent_nyd"] = False
    assert save.form_info("temp") == {"莫妮卡和{player_name}还没有一起过新年."}


def test_trick_or_treat_counts_outings_and_ignores_unrelated_data(save):
    save.content_temp = {
        "_mas_o31_tt_count": 2,
        "_mas_history_archives": {
            "2023": {"o31.tt.count": 3, "o31.mode.o31": True},
            "2024": {"o31.tt.count": 0, "unrelated": "private"},
            "2025": {"o31.tt.count": 1, "player_bday.date": 1},
        },
    }
    assert save.form_info("temp", "en") == {
        "Monika and {player_name} have recently gone trick-or-treating on Halloween.",
        "Monika and {player_name} have gone trick-or-treating on Halloween 6 times.",
    }
    save.content_temp["_mas_o31_tt_count"] = 0
    count, = save.form_info("temp")
    assert "4次" in count
    save.content_temp["_mas_history_archives"] = {}
    never, = save.form_info("temp")
    assert "还没有" in never


def test_invalid_event_values_are_not_truthy_flags_or_negative_evidence(save):
    save.content_temp = {
        "_mas_d25_spent_d25": False,
        "_mas_f14_spent_f14": "False",
        "_mas_player_bday_spent_time": None,
        "_mas_bday_said_happybday": None,
        "_mas_o31_tt_count": -1,
        "_mas_history_archives": {
            "2023": {"d25.actions.spent_d25": "True", "o31.tt.count": True},
            "2024": {"922.actions.said_happybday": None, "player_bday.spent_time": False},
        },
    }
    assert save.form_info("temp") == set()


def test_limit_counts_facts_derived_from_permanent_history(save):
    save.content = {"_mas_history_archives": {"2024": {"d25.actions.spent_d25": True}}}
    save.content_temp = {
        "_mas_d25_spent_d25": True,
        "mas_player_additions": [f"Temporary item {i}" for i in range(31)],
    }
    with pytest.raises(MaicaInputWarning, match="exceeded 32: 33"):
        save.validate()


def test_disabled_access_keeps_only_temporary_holiday_facts(save):
    save.content = {"_mas_history_archives": {"2024": {"d25.actions.spent_d25": True}}}
    save.content_temp = {"_mas_d25_spent_d25": True}
    save.fsc.maica_settings.basic.savefile_access = False
    save.fsc.vector_pool = save.fsc.embedding_conn = object()
    assert asyncio.run(save.filter_vector("圣诞")) == []
    assert asyncio.run(save._candidate_documents("圣诞", None)) == ["莫妮卡与{player_name}最近一起过了圣诞节."]


@pytest.mark.parametrize("impl", [0, 1])
def test_birthday_and_christmas_candidates_follow_overrides(save, impl):
    fsc = save.fsc
    fsc.maica_settings.verification.user_id = 1
    fsc.maica_settings.temp.chat_session = 1
    fsc.maica_settings.extra.mf_sf_access_impl = impl
    fsc.vector_pool = fsc.embedding_conn = object()
    rerank = AsyncMock(return_value={"results": []})
    complete = AsyncMock(return_value=FakeChatCompletion('{"items":[]}'))
    fsc.reranking_conn = SimpleNamespace(make_reranking=rerank)
    fsc.mfocus_conn = SimpleNamespace(make_completion=complete)
    # The index can be in a different language from the current session.
    save.content = {
        "target_lang": "en",
        "mas_player_bday": [2000, 2, 29],
        "_mas_player_bday_spent_time": True,
        "_mas_history_archives": {"2024": {"d25.actions.spent_d25": True}},
        "_mas_d25_spent_d25": True,
        "mas_player_additions": ["Something unrelated"],
    }
    birthday = "{player_name}'s birthday is 29 February, 2000."
    celebration = "Monika has recently celebrated {player_name}'s birthday."
    christmas = "Monika and {player_name} have recently spent Christmas together."
    twice = "Monika and {player_name} have spent Christmas together 2 times."
    hits = [birthday, celebration, christmas, twice]
    assert set(hits) <= save.form_info("pers", "en")
    save.filter_vector = AsyncMock(return_value=hits.copy())

    def candidates():
        asyncio.run(AgentTools(fsc, save).persistent_acquire("Do you remember my birthday?"))
        if impl == 1:
            assert rerank.await_args.kwargs["top_n"] == 2
            return rerank.await_args.kwargs["documents"]
        schema = complete.await_args.kwargs["text"]["format"]["schema"]
        return schema["$defs"]["DocEnum_1_1"]["enum"]

    assert candidates() == hits
    save.content_temp = {"_mas_d25_spent_d25": False}
    assert candidates() == [birthday, celebration, "Monika and {player_name} have spent Christmas together once."]
    save.content_temp = {"_mas_d25_spent_d25": False, "mas_player_bday": [2001, 3, 5]}
    assert set(candidates()) == {
        celebration,
        "Monika and {player_name} have spent Christmas together once.",
        "{player_name}'s birthday is 05 March, 2001.",
        next(fact for fact in save.form_info("temp", "en") if "years old" in fact),
    }
    assert save.content["mas_player_bday"] == [2000, 2, 29]
    assert save.content["_mas_d25_spent_d25"] is True


@pytest.mark.parametrize("current", [True, False])
def test_opposite_holiday_claims_never_coexist(save, current):
    save.content = {"_mas_history_archives": {}, "_mas_d25_spent_d25": current}
    save.content_temp = {"_mas_d25_spent_d25": not current}
    hits = {fact for fact in save.form_info("pers") if "圣诞" in fact}
    effective = {fact for fact in save.form_info() if "圣诞" in fact}
    assert hits.isdisjoint(effective)
    assert save._merge_temp_info(hits) == effective
    assert save._merge_temp_info(set()) == effective


def test_temporary_history_replaces_whole_archive_without_changing_the_index(save):
    save.content = {"_mas_d25_spent_d25": False, "_mas_history_archives": {}}
    original = save.form_info("pers")
    save.content_temp = {"_mas_history_archives": {"2024": {"d25.actions.spent_d25": True}}}
    assert save._merge_temp_info(set()) == {"莫妮卡与{player_name}一起过了1次圣诞节."}
    assert save.form_info("pers") == original


def test_explicit_negative_preferences_survive_until_overridden(save):
    save.content = {"_mas_pm_likes_rain": False}
    rain = "莫妮卡喜欢雨, 但{player_name}不太喜欢."
    assert rain in save.form_info("pers")
    save.content_temp = {"mas_player_additions": ["A new memory"]}
    assert save._merge_temp_info({rain}) == {rain, "A new memory"}
    save.content_temp["_mas_pm_likes_rain"] = True
    assert save._merge_temp_info({rain}) == {"莫妮卡和{player_name}都喜欢雨.", "A new memory"}


def test_no_vector_hits_and_no_temporary_facts_skip_reranking(save):
    save.fsc.vector_pool = save.fsc.embedding_conn = object()
    rerank = AsyncMock()
    save.fsc.reranking_conn = SimpleNamespace(make_reranking=rerank)
    save.filter_vector = AsyncMock(return_value=[])
    assert asyncio.run(save.filter_reranker("What music do I like?")) == []
    rerank.assert_not_awaited()
