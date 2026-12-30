import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import bcrypt
import orjson
import pytest
import sqlalchemy
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from maica.maica_utils import (
    DatabaseUtils,
    FullSocketsContainer,
    G,
    MaicaInputWarning,
    MaicaSession,
    MaicaSessionItem,
    SqlBaseData,
    SqlCropArchived,
    SqlMsCache,
    SqlBaseAuth,
    SqlUser,
    RealtimeSocketsContainer,
    SessionPersistent,
    SessionTrigger,
    crypto_object,
    online_dict,
    sqla_create_or_update,
)
from maica.maica_utils import session_mgr, stream_buffer
from maica.maica_utils.database_utils import ReadOnlySession
from maica.maica_utils.users_utils import FscUsersFuncMixin
from maica.maica_http import ShortConnHandler
from maica.initializer.migrations import migration_4, migration_5, migration_6
from maica.mtrigger.post_core_pipeliner import post_core_pipelines


def test_create_or_update_flushes_insert_and_updates_existing_row() -> None:
    async def scenario() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)
            async with session_factory() as dbs, dbs.begin():
                await sqla_create_or_update(
                    dbs,
                    SqlMsCache,
                    {"hash": "abc"},
                    {"user_id": 1, "content": "first"},
                )
            async with session_factory() as dbs, dbs.begin():
                await sqla_create_or_update(
                    dbs,
                    SqlMsCache,
                    {"hash": "abc"},
                    {"user_id": 1, "content": "second"},
                )
            async with session_factory() as dbs:
                rows = (await dbs.scalars(sqlalchemy.select(SqlMsCache))).all()
                assert len(rows) == 1
                assert rows[0].user_id == 1
                assert rows[0].content == "second"
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_partial_archive_can_create_its_first_row() -> None:
    async def scenario() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        old_factory = DatabaseUtils.SessionData
        DatabaseUtils.SessionData = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)

            fsc = FullSocketsContainer()
            verification = fsc.maica_settings.verification
            verification.user_id = 1
            verification.username = "tester"
            verification.nickname = None
            verification.email = "tester@example.com"

            session = MaicaSession(1, fsc)
            session.extend([
                MaicaSessionItem("system", "prompt"),
                MaicaSessionItem("user", "hello", target_lang="en"),
                MaicaSessionItem("assistant", "hi", target_lang="en"),
            ])
            await session.init_db()
            await session.to_partial_archive()
            session.append(MaicaSessionItem("user", "again", target_lang="en"))
            session.append(MaicaSessionItem("assistant", "welcome back", target_lang="en"))
            await session.to_partial_archive()

            async with DatabaseUtils.SessionData() as dbs:
                archive = await dbs.scalar(sqlalchemy.select(SqlCropArchived))
                assert archive is not None
                assert "hello" in archive.content
                assert "again" in archive.content
        finally:
            DatabaseUtils.SessionData = old_factory
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(("rounds", "event", "code", "archived"), [
    (16, "maica_history_slice_hint", 200, 0),
    (24, "maica_history_sliced", 204, 9),
])
def test_round_limit_notifies_and_saves_history(monkeypatch, rounds, event, code, archived):
    monkeypatch.setattr(G.A, "CALC_TOKENS", "0")
    monkeypatch.setattr(G.A, "SESSION_SLICE_KEPT", "2/3")

    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        monkeypatch.setattr(DatabaseUtils, "SessionData", async_sessionmaker(engine, expire_on_commit=False))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)

            fsc = FullSocketsContainer()
            fsc.messenger = AsyncMock()
            fsc.maica_settings.verification.user_id = 1
            fsc.maica_settings.temp.chat_session = 1
            fsc.maica_settings.update_settings(enable_mt=False, memory_concl_arc=0)
            session = MaicaSession(1, fsc)
            for i in range(rounds):
                session.append(MaicaSessionItem("user", f"q{i}", target_lang="zh"))
                session.append(MaicaSessionItem("assistant", f"a{i}"))
            original = [item.content for item in session]

            await post_core_pipelines(session, fsc, None, None)

            fsc.messenger.assert_awaited_once()
            status, message, actual_code = fsc.messenger.await_args.args
            assert (status, actual_code) == (event, code)
            assert "24 rounds" in message

            saved = MaicaSession(1, fsc)
            await saved.from_db()
            assert saved[0].role == "system"
            assert [item.content for item in saved[1:]] == original[2 * archived:]
            async with DatabaseUtils.SessionData() as dbs:
                row = await dbs.scalar(sqlalchemy.select(SqlCropArchived))
                if archived:
                    assert row.chat_session_id == saved.prim_key_id
                    assert [item["content"] for item in orjson.loads(row.content)] == original[:2 * archived]
                else:
                    assert row is None
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("calc_tokens", ["0", "1"])
def test_degraded_session_archives_and_summarizes_all_rounds(monkeypatch, calc_tokens):
    monkeypatch.setattr(G.A, "CALC_TOKENS", calc_tokens)
    monkeypatch.setattr(G.A, "SESSION_SLICE_KEPT", "2/3")
    monkeypatch.setattr(G.A, "PROMPT_AMP", "Memory{memory_concl}")
    tokenize = AsyncMock(return_value={"count": 100})
    monkeypatch.setattr("maica.maica_utils.chat_session.dld_json", tokenize)

    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        monkeypatch.setattr(DatabaseUtils, "SessionData", async_sessionmaker(engine, expire_on_commit=False))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)

            fsc = FullSocketsContainer()
            fsc.messenger = AsyncMock()
            fsc.maica_settings.verification.user_id = 1
            fsc.maica_settings.temp.chat_session = 1
            fsc.maica_settings.update_settings(enable_mt=False, gen_quality_chk=True, session_rnds_limit=10)
            completion = AsyncMock(side_effect=[
                SimpleNamespace(output_text='{"reasonability":true,"confidence":0.8}'),
                SimpleNamespace(output_text='{"reasonability":false,"confidence":0.9}'),
                SimpleNamespace(output_text='{"conclusion":"New summary"}'),
            ])
            fsc.mnerve_conn = SimpleNamespace(make_completion=completion)
            session = MaicaSession(1, fsc)
            session.sanitize()
            session[0].context.memory_concl = "Earlier summary"
            for i in range(10):
                session.append(MaicaSessionItem("user", f"q{i}", target_lang="zh"))
                session.append(MaicaSessionItem("assistant", f"a{i}"))
            turns = [f"{item.role}: {item.content}" for item in session[1:]]

            await post_core_pipelines(session, fsc, None, None)

            if calc_tokens == "1":
                tokenize.assert_awaited_once()
                payload = tokenize.await_args.kwargs["carriage"]
                assert payload == {"prompt": session[0].content}
                assert "Earlier summary" in payload["prompt"]
            else:
                tokenize.assert_not_awaited()

            recent, full, summary = [call.kwargs["input"][1]["content"] for call in completion.await_args_list]
            assert recent == "\n".join(turns[-4:])
            assert full == "\n".join(turns)
            assert summary == "Earlier summary\n" + full
            quality, sliced = fsc.messenger.await_args_list
            assert quality.args == ("maica_quality_status", [True, 0.8], 200)
            assert sliced.args[0] == "maica_history_sliced"

            saved = MaicaSession(1, fsc)
            await saved.from_db()
            assert len(saved) == 1 and saved[0].role == "system"
            assert saved[0].context.memory_concl == "New summary"
            async with DatabaseUtils.SessionData() as dbs:
                row = await dbs.scalar(sqlalchemy.select(SqlCropArchived))
                assert row.chat_session_id == saved.prim_key_id
                assert [f"{i['role']}: {i['content']}" for i in orjson.loads(row.content)] == turns
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_db_bound_object_loads_blank_text_as_empty_content() -> None:
    persistent = SessionPersistent()
    persistent.load("   ")
    assert persistent.content == {}


def test_db_reload_replaces_stored_content_and_keeps_request_state(monkeypatch) -> None:
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        monkeypatch.setattr(DatabaseUtils, "SessionData", async_sessionmaker(engine, expire_on_commit=False))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)

            fsc = FullSocketsContainer()
            fsc.maica_settings.verification.user_id = 1
            save = SessionPersistent(1, fsc)
            save.load({"mas_playername": "Old name"})
            save.content_temp = {"mas_playername": "This request"}
            await save.from_db()  # Newly created row with NULL content.
            assert save.text == "" and save.content == {}
            assert save.pname == "This request"

            stored = {"mas_playername": "Saved name"}
            save.load(stored)
            await save.to_db(skip_sync=True)
            await save.from_db()
            assert save.content == stored and save.pname == "This request"
            save.on_acquire()
            assert save.pname == "Saved name"

            triggers = SessionTrigger(1, fsc)
            await triggers.to_db(skip_sync=True)  # Explicitly cleared row with blank text.
            triggers.load([{"template": "common_affection_template", "name": "alter_affection"}])
            triggers.content_temp = [{"template": "memory_writeback_template", "name": "write_memory"}]
            assert {t.name for t in triggers._get_triggers()} == {"alter_affection", "write_memory"}
            await triggers.from_db()
            assert triggers.text == "" and triggers.content == []
            assert [t.name for t in triggers._get_triggers()] == ["write_memory"]
            triggers.clear()
            assert triggers.content_temp == [] and triggers._get_triggers() == []

            session = MaicaSession(1, fsc)
            session.append(MaicaSessionItem("user", "Stale message"))
            await session.from_db()
            assert not session and session.content == [] and session.text == ""
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(("cls", "invalid", "temporary"), [
    (SessionPersistent, {"mas_player_additions": "invalid"}, {"mas_playername": "This request"}),
    (SessionTrigger, [{}], [{"template": "memory_writeback_template", "name": "write_memory"}]),
])
def test_rejected_upload_discards_only_the_uploaded_content(cls, invalid, temporary) -> None:
    fsc = FullSocketsContainer()
    fsc.maica_settings.verification.user_id = 1
    obj = cls(1, fsc)
    obj.content_temp = temporary
    obj.load(invalid)
    with pytest.raises(MaicaInputWarning):
        asyncio.run(obj.to_db(skip_sync=True))
    assert obj.text == "" and obj.content == type(invalid)()
    assert obj.content_temp == temporary
    obj.reset()
    assert obj.content_temp == type(temporary)()


def test_trigger_table_supports_frontend_managed_session_minus_one() -> None:
    async def scenario() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        old_factory = DatabaseUtils.SessionData
        DatabaseUtils.SessionData = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)

            fsc = FullSocketsContainer()
            fsc.maica_settings.verification.user_id = 1

            trigger = SessionTrigger(-1, fsc)
            trigger.load([])
            await trigger.to_db(skip_sync=True)

            loaded = SessionTrigger(-1, fsc)
            await loaded.from_db()

            assert loaded.prim_key_id == trigger.prim_key_id
            assert loaded.content == []
        finally:
            DatabaseUtils.SessionData = old_factory
            await engine.dispose()

    asyncio.run(scenario())


def test_trigger_http_schema_accepts_session_minus_one() -> None:
    query = ShortConnHandler._tr_m.model_validate(
        {
            "access_token": "token",
            "chat_session": -1,
            "content": [],
        }
    )

    assert query.chat_session == -1


def test_persistent_info_respects_temp_and_persistent_boundaries() -> None:
    fsc = FullSocketsContainer()
    fsc.maica_settings.basic.target_lang = "en"
    persistent = SessionPersistent(fsc=fsc)

    persistent.content = {
        "mas_playername": "Persistent Player",
        "mas_monikaname": "Persistent Nickname",
        "mas_player_bday": [2000, 1, 2],
        "mas_affection": 100,
    }
    temporary_only = "\n".join(persistent.form_info(where="temp"))
    assert "Persistent Player" not in temporary_only
    assert "Persistent Nickname" not in temporary_only
    assert "2000" not in temporary_only
    assert "new lovers" not in temporary_only

    persistent.content = {}
    persistent.content_temp = {
        "mas_playername": "Temporary Player",
        "mas_monikaname": "Temporary Nickname",
        "mas_player_bday": [2001, 2, 3],
        "mas_affection": 200,
    }
    persistent_only = "\n".join(persistent.form_info(where="pers"))
    assert "Temporary Player" not in persistent_only
    assert "Temporary Nickname" not in persistent_only
    assert "2001" not in persistent_only
    assert "harmonious lovers" not in persistent_only


def test_persistent_info_accepts_explicit_target_language() -> None:
    fsc = FullSocketsContainer()
    fsc.maica_settings.basic.target_lang = "zh"
    persistent = SessionPersistent(fsc=fsc)
    persistent.content = {
        "target_lang": "en",
        "mas_playername": "Persistent Player",
    }

    english = persistent.form_info(where="pers", target_lang="en")

    assert "{player_name}'s real name is Persistent Player." in english
    assert fsc.maica_settings.basic.target_lang == "zh"


def test_temp_info_limit_does_not_count_persistent_basic_fields() -> None:
    fsc = FullSocketsContainer()
    persistent = SessionPersistent(fsc=fsc)
    persistent.content = {
        "mas_playername": "Persistent Player",
        "mas_player_additions": ["Persistent item"],
    }
    persistent.content_temp = {
        "mas_player_additions": [f"Temporary item {index}" for index in range(32)]
    }

    persistent.validate()
    persistent.validate()
    assert len(persistent.form_info(where="temp")) == 32
    assert "Persistent item" not in persistent.form_info(where="temp")
    assert len(persistent.content_temp["mas_player_additions"]) == 32

    persistent.content_temp["mas_player_additions"].append("One more item")
    with pytest.raises(MaicaInputWarning, match="exceeded 32: 33"):
        persistent.validate()


def test_monika_nickname_rejects_non_string_values() -> None:
    fsc = FullSocketsContainer()
    persistent = SessionPersistent(fsc=fsc)
    persistent.content_temp = {"mas_monikaname": 123}

    with pytest.raises(MaicaInputWarning, match="mas_monikaname must be a string"):
        _ = persistent.mname


def test_dbo_acquire_binds_fsc_only_while_holding_lock() -> None:
    async def scenario() -> None:
        def make_fsc() -> FullSocketsContainer:
            fsc = FullSocketsContainer()
            fsc.maica_settings.verification.user_id = 1
            fsc.maica_settings.temp.chat_session = 0
            return fsc

        session_mgr._sessions_index["session_triggers"].clear()
        first_fsc = make_fsc()
        second_fsc = make_fsc()
        second_seen: list[bool] = []
        waiter = None

        async def second_request() -> None:
            async with session_mgr.acquire_dbo("trigger", second_fsc) as trigger:
                second_seen.append(trigger.fsc is second_fsc)
                trigger._check_ess()

        try:
            async with session_mgr.acquire_dbo("trigger", first_fsc) as trigger:
                waiter = asyncio.create_task(second_request())
                await asyncio.sleep(0)
                assert trigger.fsc is first_fsc

            await waiter
            assert second_seen == [True]
        finally:
            if waiter is not None and not waiter.done():
                await waiter
            session_mgr._sessions_index["session_triggers"].clear()

    asyncio.run(scenario())


def test_session_and_buffer_gc_remove_only_stale_unlocked_entries() -> None:
    class Destroyable:
        def __init__(self) -> None:
            self.lock = asyncio.Lock()
            self.is_destroyed = False

        def destroy(self) -> None:
            self.is_destroyed = True

    session_mgr._sessions_index["maica_sessions"].clear()
    stale = Destroyable()
    session_mgr._sessions_index["maica_sessions"][(1, 1)] = [stale, 1.0]
    assert session_mgr.dbos_gc(time.time()) == [("maica_sessions", (1, 1))]
    assert stale.is_destroyed

    stream_buffer._buffers_index.clear()
    stream_buffer._buffers_index[1] = [stream_buffer.StreamBuffer(), 1.0]
    assert stream_buffer.buffers_gc(time.time()) == [1]


def test_current_schema_migration_is_idempotent_on_sqlite() -> None:
    async def scenario() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        old_engine = DatabaseUtils.engine_data
        old_milvus = G.A.MILVUS_ADDR
        DatabaseUtils.engine_data = engine
        G.A.MILVUS_ADDR = ""
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)
            await migration_4.migrate()
            await migration_4.migrate()
            await migration_5.migrate()
            await migration_5.migrate()
            await migration_6.migrate()
            await migration_6.migrate()
        finally:
            DatabaseUtils.engine_data = old_engine
            G.A.MILVUS_ADDR = old_milvus
            await engine.dispose()

    asyncio.run(scenario())


def test_mspire_prompt_migration_adds_nullable_column_without_touching_rows() -> None:
    async def scenario() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        old_engine = DatabaseUtils.engine_data
        DatabaseUtils.engine_data = engine
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    sqlalchemy.text(
                        """
                        CREATE TABLE ms_cache (
                            spire_id INTEGER PRIMARY KEY,
                            user_id INTEGER NOT NULL,
                            hash VARCHAR(255) NOT NULL,
                            content TEXT,
                            timestamp DATETIME
                        )
                        """
                    )
                )
                await conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO ms_cache (spire_id, user_id, hash, content) "
                        "VALUES (1, 7, 'legacy-hash', 'legacy-content')"
                    )
                )

            await migration_6.migrate()
            await migration_6.migrate()

            async with engine.connect() as conn:
                columns = await conn.run_sync(
                    lambda sync_conn: sqlalchemy.inspect(sync_conn).get_columns("ms_cache")
                )
                assert [column["name"] for column in columns].count("prompt") == 1
                row = (
                    await conn.execute(
                        sqlalchemy.text(
                            "SELECT hash, content, prompt FROM ms_cache WHERE spire_id = 1"
                        )
                    )
                ).one()
                assert tuple(row) == ("legacy-hash", "legacy-content", None)
        finally:
            DatabaseUtils.engine_data = old_engine
            await engine.dispose()

    asyncio.run(scenario())


def test_new_websocket_login_atomically_replaces_stale_session() -> None:
    class FakeWebSocket:
        def __init__(self, lock):
            self.lock = lock
            self.closed = False
            self.sent = []

        async def send(self, payload):
            self.sent.append(payload)

        async def close(self, *_args):
            self.closed = True
            if self.lock.locked():
                self.lock.release()

    async def scenario() -> None:
        auth_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        data_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        old_auth, old_data = DatabaseUtils.SessionAuth, DatabaseUtils.SessionData
        old_public, old_private = crypto_object.public_key, crypto_object.private_key
        try:
            async with auth_engine.begin() as conn:
                await conn.run_sync(SqlBaseAuth.metadata.create_all)
            async with data_engine.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)

            setup_auth = async_sessionmaker(auth_engine, expire_on_commit=False)
            async with setup_auth() as dbs, dbs.begin():
                dbs.add(
                    SqlUser(
                        id=1,
                        username="tester",
                        nickname=None,
                        email="tester@example.com",
                        is_email_confirmed=True,
                        password=bcrypt.hashpw(b"secret", bcrypt.gensalt(rounds=4)).decode(),
                        suspended_until=None,
                    )
                )

            DatabaseUtils.SessionAuth = async_sessionmaker(
                auth_engine,
                class_=ReadOnlySession,
                expire_on_commit=False,
            )
            DatabaseUtils.SessionData = async_sessionmaker(data_engine, expire_on_commit=False)
            private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            crypto_object.private_key = private_key
            crypto_object.public_key = private_key.public_key()
            G.A.F2B_COUNT = "20"
            G.A.F2B_TIME = "600"
            G.A.KICK_STALE_CONNS = "1"
            token = await FscUsersFuncMixin.TokenCridential(
                username="tester",
                password="secret",
            ).generate_token()

            first_lock = asyncio.Lock()
            await first_lock.acquire()
            first_ws = FakeWebSocket(first_lock)
            first_rsc = RealtimeSocketsContainer(session_lock=first_lock)
            first_rsc.websocket = first_ws
            first = FullSocketsContainer(rsc=first_rsc)
            await first.login(token)

            second_lock = asyncio.Lock()
            await second_lock.acquire()
            second_ws = FakeWebSocket(second_lock)
            second_rsc = RealtimeSocketsContainer(session_lock=second_lock)
            second_rsc.websocket = second_ws
            second = FullSocketsContainer(rsc=second_rsc)
            await second.login(token)

            assert online_dict[1][0] is second
            assert first_ws.closed
            second_lock.release()
        finally:
            online_dict.clear()
            DatabaseUtils.SessionAuth, DatabaseUtils.SessionData = old_auth, old_data
            crypto_object.public_key, crypto_object.private_key = old_public, old_private
            await auth_engine.dispose()
            await data_engine.dispose()

    asyncio.run(scenario())
