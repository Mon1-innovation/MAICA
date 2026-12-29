import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from maica.maica_utils import (
    BilingualText,
    FullSocketsContainer,
    G,
    MaicaDbError,
    MaicaSession,
    MaicaSessionItem,
    replace_prompt_placeholders,
)
from maica.mfocus.pre_core_pipeliner import pre_core_pipelines


def make_session(rounds: int) -> MaicaSession:
    session = MaicaSession(1, FullSocketsContainer())
    session.prim_key_id = 42
    session.sanitize()
    session[0].context.memory_concl = "Earlier conversation"
    for i in range(rounds):
        session.append(MaicaSessionItem("user", "x", target_lang="zh"))
        session.append(MaicaSessionItem("assistant", f"reply {i}"))
    return session


@pytest.mark.parametrize(("rounds", "limit", "status", "kept"), [
    (15, 24, 0, 15),
    (16, 24, 1, 16),
    (23, 24, 1, 23),
    (24, 24, 2, 15),
    (120, 24, 2, 15),
    (10, 10, 2, 5),
    (24, -1, 0, 24),
])
def test_crop_counts_completed_rounds_and_archives_oldest_first(monkeypatch, rounds, limit, status, kept):
    monkeypatch.setattr(G.A, "CALC_TOKENS", "0")
    monkeypatch.setattr(G.A, "SESSION_SLICE_KEPT", "2/3")
    session = make_session(rounds)
    session.fsc.maica_settings.basic.session_rnds_limit = limit
    session.insert(2, MaicaSessionItem("misc", preserved={"role": "tool", "content": "result"}))
    original = session[:]

    archive, actual = asyncio.run(session.crop_length())

    assert actual == status
    assert session[0] is original[0]
    assert archive.prim_key_id == session.prim_key_id
    assert archive[0].context.memory_concl == "Earlier conversation"
    assert archive[1:] + session[1:] == original[1:]
    if status == 2:
        assert archive[-1].role == "assistant"
        assert session[1:] == original[-2 * kept:]
    else:
        assert len(archive) == 1


@pytest.mark.parametrize(("sizes", "round_limit", "status", "kept"), [
    ([500], 12, 1, 1),                     # Length warning only
    ([1] * 6, 12, 1, 6),                   # Round warning only
    ([993] + [1] * 7, 12, 2, 5),           # Length triggers, rounds require more trimming
    ([1] * 7 + [100] * 5, 12, 2, 4),       # Rounds trigger, length still at warning
    ([100] * 12, 12, 2, 4),                # Both trigger
    ([993] + [1] * 7, -1, 2, 7),           # Only length is enabled
])
def test_crop_stops_below_both_warning_thresholds(monkeypatch, sizes, round_limit, status, kept):
    async def tokenize(url, *, method, carriage):
        return {"count": sum(len(m["content"]) for m in carriage["messages"] if m["role"] == "user")}

    monkeypatch.setattr(G.A, "CALC_TOKENS", "1")
    monkeypatch.setattr(G.A, "SESSION_SLICE_KEPT", "1/2")
    monkeypatch.setattr("maica.maica_utils.chat_session.dld_json", tokenize)
    session = make_session(len(sizes))
    session.fsc.maica_settings.update_settings(session_len_limit=1000, session_rnds_limit=round_limit)
    for item, size in zip(session[1::2], sizes):
        item.content = "x" * size
    expected = session[-2 * kept:]

    archive, actual = asyncio.run(session.crop_length())

    assert actual == status
    assert session[1:] == expected
    assert len(archive) == 1 + 2 * (len(sizes) - kept)


@pytest.mark.parametrize(("rounds", "enabled", "status"), [
    (15, True, 0),
    (16, True, 1),
    (24, False, 2),
])
def test_trim_quality_check_skipped_before_limit_or_when_disabled(monkeypatch, rounds, enabled, status):
    monkeypatch.setattr(G.A, "CALC_TOKENS", "0")
    monkeypatch.setattr(G.A, "SESSION_SLICE_KEPT", "2/3")
    session = make_session(rounds)
    session.fsc.maica_settings.update_settings(trim_quality_chk=enabled)
    completion = AsyncMock()
    session.fsc.mnerve_conn = SimpleNamespace(make_completion=completion)

    _, actual = asyncio.run(session.crop_length())

    assert actual == status
    completion.assert_not_awaited()


@pytest.mark.parametrize(("response", "status", "kept"), [
    (SimpleNamespace(output_text='{"reasonability":false,"confidence":0.9}'), 3, 0),
    (SimpleNamespace(output_text='{"reasonability":true,"confidence":0.9}'), 2, 1),
    (SimpleNamespace(output_text="invalid"), 2, 1),
])
def test_length_trim_checks_even_short_conversations(monkeypatch, response, status, kept):
    monkeypatch.setattr(G.A, "CALC_TOKENS", "1")
    monkeypatch.setattr(G.A, "SESSION_SLICE_KEPT", "2/3")
    tokenize = AsyncMock(side_effect=[{"count": 1000}, {"count": 100}])
    monkeypatch.setattr("maica.maica_utils.chat_session.dld_json", tokenize)
    session = make_session(2)
    session.fsc.maica_settings.update_settings(session_len_limit=1000, session_rnds_limit=-1)
    completion = AsyncMock(return_value=response)
    session.fsc.mnerve_conn = SimpleNamespace(make_completion=completion)
    original = session[:]

    archive, actual = asyncio.run(session.crop_length())

    completion.assert_awaited_once()
    assert actual == status
    assert len(session) == 1 + 2 * kept
    assert session[0] is original[0]
    assert archive[1:] + session[1:] == original[1:]


def test_trim_quality_error_propagates_before_cropping(monkeypatch):
    monkeypatch.setattr(G.A, "CALC_TOKENS", "0")
    monkeypatch.setattr(G.A, "SESSION_SLICE_KEPT", "2/3")
    session = make_session(24)
    session.fsc.mnerve_conn = SimpleNamespace(make_completion=AsyncMock(side_effect=TimeoutError))
    original = session[:]

    with pytest.raises(TimeoutError):
        asyncio.run(session.crop_length())

    assert session == original


def test_crop_cannot_discard_the_system_prompt(monkeypatch):
    monkeypatch.setattr(G.A, "CALC_TOKENS", "1")
    monkeypatch.setattr(G.A, "SESSION_SLICE_KEPT", "1/2")
    tokenize = AsyncMock(side_effect=[{"count": 1000}, {"count": 500}])
    monkeypatch.setattr("maica.maica_utils.chat_session.dld_json", tokenize)
    session = make_session(1)
    session.fsc.maica_settings.basic.session_len_limit = 1000
    original = session[:]

    with pytest.raises(MaicaDbError, match="System prompt alone"):
        asyncio.run(session.crop_length())

    assert tokenize.await_args.kwargs["carriage"] == {"prompt": session[0].content}
    assert session == original


def test_wrapped_save_does_not_create_an_archive_on_warning(monkeypatch):
    monkeypatch.setattr(G.A, "CALC_TOKENS", "0")
    monkeypatch.setattr(G.A, "SESSION_SLICE_KEPT", "2/3")
    session = make_session(16)
    session.to_db = AsyncMock()
    save_archive = AsyncMock()
    monkeypatch.setattr(MaicaSession, "to_partial_archive", save_archive)

    assert asyncio.run(session.wrapped_save()) == 1
    session.to_db.assert_awaited_once()
    save_archive.assert_not_awaited()


def test_mfocus_summary_replaces_raw_tool_data_but_keeps_late_prediction():
    item = MaicaSessionItem("user", "Good night!", target_lang="en")
    item.context.known_info.update(time_acquire="01:11:15", generated_guidance="It is late.")
    assert item.form_known_info() == "It is late."

    item.context.known_info["mt_prediction"] = BilingualText("可以退出游戏.", "You can quit the game.")
    assert item.form_known_info() == "\n- It is late.\n- You can quit the game."
    assert item.context.known_info["generated_guidance"] == "It is late."


def test_monika_nickname_pipeline_does_not_require_player_name() -> None:
    async def scenario() -> None:
        fsc = FullSocketsContainer()
        settings = fsc.maica_settings
        settings.basic.enable_mf = False
        settings.basic.enable_mt = False
        settings.extra.mf_const_tools = 0
        settings.extra.mf_const_sf_access = 0
        settings.extra.prompt_monika_nickname = True

        session = MaicaSession()
        session.append(MaicaSessionItem("user", "hello", target_lang="en"))
        persistent = SimpleNamespace(pname=None, mname="Mia")

        await pre_core_pipelines(
            session=session,
            fsc=fsc,
            sp=persistent,
            st=SimpleNamespace(),
        )

        assert session[-1].context.player_name == "[player]"
        assert session[-1].context.monika_nickname == "Mia"

    asyncio.run(scenario())


def test_prompt_placeholder_replacement_preserves_braces_in_values() -> None:
    dynamic_info = '{"items": ["one", "two"]}'

    result = replace_prompt_placeholders(
        "Known: {known_info}; malformed: {known_info; literal: [x]",
        {"known_info": dynamic_info},
    )

    assert result == f"Known: {dynamic_info}; malformed: {{known_info; literal: [x]"


def test_prompt_placeholder_replacement_supports_multiple_passes() -> None:
    first_pass = replace_prompt_placeholders(
        "Context: {known_info}",
        {"known_info": "From {player_name}"},
    )

    assert replace_prompt_placeholders(first_pass, {"player_name": "Alice"}) == "Context: From Alice"


def test_prompt_placeholder_replacement_preserves_escaped_braces() -> None:
    assert replace_prompt_placeholders("Literal: {{known_info}}", {"known_info": "value"}) == "Literal: {{known_info}}"
