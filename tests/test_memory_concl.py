import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from maica.maica_utils import FullSocketsContainer, G, MaicaSession, MaicaSessionItem
from maica.maica_utils.output_limits import MEMORY_CONCL_LIMIT
from maica.mtools import memory_concl
from maica.mtools.post_proc_rt import TalkSplitV2


def conclude(answer, lang="zh", prior=None):
    fsc = FullSocketsContainer()
    fsc.maica_settings.basic.target_lang = lang
    response = SimpleNamespace(output_text=json.dumps({"conclusion": answer}, ensure_ascii=False))
    completion = AsyncMock(return_value=response)
    fsc.mfocus_conn = SimpleNamespace(make_completion=completion)

    archive = MaicaSession()
    archive.sanitize()
    archive[0].context.memory_concl = prior
    archive.append(MaicaSessionItem("user", "hello", target_lang=lang))
    result = asyncio.run(memory_concl(archive, fsc))
    completion.assert_awaited_once()
    return result, completion.await_args.kwargs


@pytest.mark.parametrize(("lang", "limit"), [("zh", 350), ("en", 1000), ("auto", 1000)])
def test_only_the_outgoing_string_schema_limits_generation(lang, limit):
    result, request = conclude("x" * (limit + 1), lang, prior="old")
    schema = request["text"]["format"]["schema"]
    variants = schema["properties"]["conclusion"]["anyOf"]
    assert {"type": "string", "maxLength": limit} in variants
    assert {"type": "null"} in variants
    assert result == "x" * limit


@pytest.mark.parametrize(("lang", "char", "limit"), [
    ("zh", "字", 350),
    ("zh", "a", 350),
    ("en", "a", 1000),
    ("auto", "a", 1000),
    ("auto", "字", 350),
    ("en", "😀", 262),
])
def test_memory_limits_apply_even_when_the_model_ignores_the_requested_language(lang, char, limit):
    exact = char * limit
    assert conclude(exact, lang)[0] == exact
    result, _ = conclude(exact + char, lang, prior="old")
    assert result == exact


def test_mixed_memory_stops_before_an_incomplete_utf8_character():
    prefix = "a" * 749 + "字" * 100
    assert conclude(prefix + "😀", "auto")[0] == prefix


def test_memory_checks_for_an_unfinished_tail_near_the_generation_limit():
    zh = "字" * 320 + "。"
    assert conclude(zh + "余" * 11)[0] == zh + "余" * 11
    assert conclude(zh + "余" * 12)[0] == zh
    assert conclude(zh + "余" * 29)[0] == zh
    complete = zh + "“" + "余" * 26 + "！”"
    assert conclude(complete)[0] == complete
    quoted = "“" + zh + "”"
    assert conclude(quoted + "余" * 25)[0] == quoted
    # Existing summaries should not lose another sentence each time they are reused.
    prior = zh + "余" * 29
    assert conclude(None, prior=prior)[0] == prior


def test_memory_prefers_complete_sentences_then_words_when_over_limit():
    zh = "字" * 320 + "。"
    assert conclude(zh + "余" * 30)[0] == zh
    en = "a" * 950 + "."
    assert conclude(en + " Another sentence" * 4, "en")[0] == en
    word = "Short. " + "a" * 990
    assert conclude(word + " unfinished", "en")[0] == word


@pytest.mark.parametrize(("stop", "tail"), [
    (";", " Dr. Smith paid 3.14 at example.com for 1 ~ 2 items"),
    (",", " (really!) [why?] well-known"),
    ("!", " A later sentence. More text"),
])
def test_memory_and_streaming_share_break_priorities_and_connector_checks(stop, tail):
    expected = "a" * 920 + stop
    text = expected + tail + "x" * 100
    stream = TalkSplitV2(split_limit=1000)
    stream.add_part(text)
    assert stream.split_present_sentence() == expected
    assert MEMORY_CONCL_LIMIT.truncate(text, "en") == expected


def test_memory_does_not_use_the_streaming_overflow_allowance():
    prefix = "a" * 1000
    stream = TalkSplitV2(split_limit=1000)
    stream.add_part(prefix + "!")
    assert stream.split_present_sentence() == prefix + "!"
    assert MEMORY_CONCL_LIMIT.truncate(prefix + "!", "en") == prefix


def test_memory_counts_the_stored_player_placeholder_and_keeps_it_whole():
    assert conclude("[player]喜欢音乐。")[0] == "{player_name}喜欢音乐。"
    assert conclude("字" * 337 + "[player]继续")[0] == "字" * 337 + "{player_name}"
    prefix = "字" * 342
    assert conclude(prefix + "[player]")[0] == prefix
    assert conclude(prefix + "{player_")[0] == prefix


@pytest.mark.parametrize("empty", [None, "", " \n ", ["invalid"]])
def test_memory_bounds_the_previous_summary_in_both_request_and_fallback(empty):
    expected = "旧" * 350
    result, request = conclude(empty, prior=expected + "多余的部分")
    assert request["input"][1]["content"] == expected + "\nuser: hello"
    assert result == expected
    assert conclude(empty)[0] is None


def test_reset_without_new_turns_reuses_memory_without_calling_the_model():
    fsc = FullSocketsContainer()
    completion = AsyncMock()
    fsc.mfocus_conn = SimpleNamespace(make_completion=completion)
    session = MaicaSession()

    assert asyncio.run(memory_concl(session, fsc)) is None
    session.sanitize()
    assert asyncio.run(memory_concl(session, fsc)) is None
    session[0].context.memory_concl = "旧" * 400
    assert asyncio.run(memory_concl(session, fsc)) == "旧" * 350
    completion.assert_not_awaited()


@pytest.mark.parametrize(("memory", "player", "expected"), [
    ("字" * 500, "Alice", "字" * 350),
    ("字" * 340 + "。未完", "Alice", "字" * 340 + "。未完"),
    ("{player_name}" * 20, "A" * 20, "A" * 350),
    ("字" * 348 + "{player_name}", "[player]", "字" * 348),
], ids=["legacy", "near-limit", "long-name", "partial-placeholder"])
def test_prompt_limits_legacy_memory_after_name_expansion_without_mutating_it(monkeypatch, memory, player, expected):
    monkeypatch.setattr(G.A, "PROMPT_ZMP", "Memory{memory_concl}")
    monkeypatch.setattr(G.A, "PROMPT_ZKP", "Known {known_info}")
    session = MaicaSession()
    session.sanitize()
    session[0].context.memory_concl = memory
    user = MaicaSessionItem("user", "Hi {player_name}", target_lang="zh")
    user.context.player_name = player
    user.context.known_info["generated_guidance"] = "facts about {player_name}"
    session.append(user)

    messages = session.utilize(manual_prompt="For {player_name}")
    assert messages[0]["content"] == f"For {player}\nKnown facts about {player}\nMemory\n{expected}"
    assert messages[1]["content"] == f"Hi {player}"
    assert session[0].context.memory_concl == memory
