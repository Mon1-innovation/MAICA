import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import sqlalchemy
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from maica.maica_utils import (
    DatabaseUtils,
    FullSocketsContainer,
    G,
    MaicaDbError,
    SessionPersistent,
    SqlBaseData,
    SqlPersistent,
    SqlVectorReference,
)
from maica.maica_utils.connection_mixin import MilvusSearchMixin
from maica.maica_http import ShortConnHandler
from maica.initializer.migrations.migration_5 import _is_reference_collection
from maica.mfocus.agent_modules import AgentTools


class FakeEmbeddingConnection:
    def __init__(self):
        self.inputs = []

    async def make_embedding(self, input):
        self.inputs.extend(input)
        return SimpleNamespace(
            data=[SimpleNamespace(embedding=[float(len(item))]) for item in input]
        )


class FakeVectorStore(MilvusSearchMixin):
    db = "test_vectors"

    def __init__(self):
        self.pool = self
        self.vectors = {}
        self.fail_deletes = False
        self._write_lock = asyncio.Lock()

    async def _query_vectors(self, content_hashes):
        return {
            content_hash: self.vectors[content_hash]["raw_text"]
            for content_hash in content_hashes
            if content_hash in self.vectors
        }

    async def insert(self, collection_name, data, consistency_level):
        assert collection_name == self.db
        assert consistency_level == "Strong"
        for row in data:
            self.vectors[row["content_hash"]] = row

    async def delete(self, collection_name, ids, consistency_level):
        assert collection_name == self.db
        assert consistency_level == "Strong"
        if self.fail_deletes:
            raise RuntimeError("Milvus delete failed")
        for content_hash in ids:
            self.vectors.pop(content_hash, None)

    async def search(self, collection_name, filter, data, output_fields, **kwargs):
        assert collection_name == self.db
        assert "content_hash in" in filter
        hits = [
            {"distance": 1.0, "entity": {"raw_text": row["raw_text"]}}
            for content_hash, row in self.vectors.items()
            if content_hash in filter
        ]
        return [hits]


def test_reference_collection_schema_check_includes_vector_dimensions() -> None:
    description = {
        "fields": [
            {"name": "content_hash", "is_primary": True},
            {"name": "raw_text"},
            {"name": "vector", "params": {"dim": 768}},
        ]
    }
    assert _is_reference_collection(description, 768)
    assert not _is_reference_collection(description, 1024)


def test_vectors_are_shared_and_deleted_after_the_last_reference(monkeypatch) -> None:
    # The simulated delete failure logs a warning even when this suite runs without app initialization.
    monkeypatch.setattr(G.A, "DEBUG_WARNS", "0")

    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        old_factory = DatabaseUtils.SessionData
        DatabaseUtils.SessionData = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)

            store = FakeVectorStore()
            embedding = FakeEmbeddingConnection()
            first_scope = {"user_id": 1, "chat_session_num": 1}
            second_scope = {"user_id": 1, "chat_session_num": 2}

            await store.cross_insert(embedding, ["shared", "first only"], **first_scope)
            await store.cross_insert(embedding, ["shared"], **second_scope)

            assert sorted(embedding.inputs) == ["first only", "shared"]
            assert len(store.vectors) == 2
            assert await store.audit_reference_consistency() == set()

            missing_hash = store._content_hash("shared")
            missing_vector = store.vectors.pop(missing_hash)
            assert await store.audit_reference_consistency() == {missing_hash}
            store.vectors[missing_hash] = missing_vector
            async with DatabaseUtils.SessionData() as dbs:
                refs = (await dbs.scalars(sqlalchemy.select(SqlVectorReference))).all()
                assert len(refs) == 3

            results = await store.embed_search(embedding, ["query"], **second_scope)
            assert results == ["shared"]

            store.fail_deletes = True
            await store.cross_insert(embedding, [], **first_scope)
            async with DatabaseUtils.SessionData() as dbs:
                refs = (await dbs.scalars(sqlalchemy.select(SqlVectorReference))).all()
                assert len(refs) == 1
            assert len(store.vectors) == 2

            store.fail_deletes = False
            await store.cross_insert(embedding, [], **first_scope)
            assert {row["raw_text"] for row in store.vectors.values()} == {"shared", "first only"}

            await store.cross_insert(embedding, [], **second_scope)
            assert {row["raw_text"] for row in store.vectors.values()} == {"first only"}

            await store.cross_insert(
                embedding,
                ["backend data"],
                user_id=-1,
                chat_session_num=0,
            )
            results = await store.embed_search(
                embedding,
                ["query"],
                user_id=-1,
                chat_session_num=0,
            )
            assert results == ["backend data"]

            collision_hash = store._content_hash("collision input")
            store.vectors[collision_hash] = {"raw_text": "different text", "vector": [1.0]}
            with pytest.raises(MaicaDbError, match="SHA-256 collision"):
                await store.cross_insert(
                    embedding,
                    ["collision input"],
                    user_id=1,
                    chat_session_num=1,
                )
        finally:
            DatabaseUtils.SessionData = old_factory
            await engine.dispose()

    asyncio.run(scenario())


def test_vector_rotation_keeps_persistent_text_and_shared_vectors() -> None:
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        old_factory = DatabaseUtils.SessionData
        DatabaseUtils.SessionData = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)

            now = datetime.datetime.now()
            async with DatabaseUtils.SessionData() as dbs, dbs.begin():
                dbs.add_all([
                    SqlPersistent(
                        user_id=1,
                        chat_session_num=1,
                        content="old archive",
                        timestamp=now - datetime.timedelta(hours=48),
                    ),
                    SqlPersistent(
                        user_id=1,
                        chat_session_num=2,
                        content="recent archive",
                        timestamp=now,
                    ),
                ])

            store = FakeVectorStore()
            embedding = FakeEmbeddingConnection()
            await store.cross_insert(
                embedding,
                ["old only", "shared"],
                user_id=1,
                chat_session_num=1,
            )
            await store.cross_insert(
                embedding,
                ["recent only", "shared"],
                user_id=1,
                chat_session_num=2,
            )
            await store.cross_insert(
                embedding,
                ["system data"],
                user_id=-1,
                chat_session_num=0,
            )

            scopes, references = await store.rotate_vector_references(
                now - datetime.timedelta(hours=24)
            )

            assert (scopes, references) == (1, 2)
            async with DatabaseUtils.SessionData() as dbs:
                refs = (await dbs.scalars(sqlalchemy.select(SqlVectorReference))).all()
                persistent = (
                    await dbs.scalar(
                        sqlalchemy.select(SqlPersistent).where(
                            SqlPersistent.user_id == 1,
                            SqlPersistent.chat_session_num == 1,
                        )
                    )
                )

            assert {(ref.user_id, ref.chat_session_num, ref.content_hash) for ref in refs} == {
                (1, 2, store._content_hash("recent only")),
                (1, 2, store._content_hash("shared")),
                (-1, 0, store._content_hash("system data")),
            }
            assert persistent.content == "old archive"
            assert {row["raw_text"] for row in store.vectors.values()} == {
                "recent only",
                "shared",
                "system data",
            }
        finally:
            DatabaseUtils.SessionData = old_factory
            await engine.dispose()

    asyncio.run(scenario())


def test_vector_search_rebuilds_scope_from_persistent_archive() -> None:
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        old_factory = DatabaseUtils.SessionData
        DatabaseUtils.SessionData = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)

            store = FakeVectorStore()
            embedding = FakeEmbeddingConnection()
            fsc = FullSocketsContainer()
            fsc.maica_settings.verification.user_id = 1
            fsc.maica_settings.temp.chat_session = 1
            fsc.maica_settings.basic.target_lang = "zh"
            fsc.vector_pool = store
            fsc.embedding_conn = embedding
            persistent = SessionPersistent(session_num=1, fsc=fsc)
            persistent.load({
                "target_lang": "en",
                "mas_playername": "Alice",
            })
            await persistent.to_db(skip_sync=True)

            await store.cross_insert(
                embedding,
                ["stale vector"],
                user_id=1,
                chat_session_num=1,
            )
            results = await persistent.filter_vector("query", topk=100)

            assert "{player_name}'s real name is Alice." in results
            assert "stale vector" not in results
            assert fsc.maica_settings.basic.target_lang == "zh"
        finally:
            DatabaseUtils.SessionData = old_factory
            await engine.dispose()

    asyncio.run(scenario())


def test_vector_only_memory_keeps_milvus_rank_and_first_occurrence() -> None:
    store = FakeVectorStore()
    store._reference_hashes = AsyncMock(return_value={"ref"})
    store.search = AsyncMock(return_value=[[
        {"distance": score, "entity": {"raw_text": text}}
        for score, text in [(0.96, "Zebra"), (0.86, "Apple"), (0.75, "Zebra"), (0.45, "Book"), (0.44, "Other")]
    ]])
    fsc = FullSocketsContainer()
    fsc.maica_settings.verification.user_id = 1
    fsc.maica_settings.extra.mf_sf_access_impl = 2
    fsc.vector_pool = store
    fsc.embedding_conn = FakeEmbeddingConnection()
    save = SessionPersistent(1, fsc)
    save._sync_vectors_from_db = AsyncMock()
    save.content_temp = {"mas_player_additions": ["Temporary memory"]}

    text, facts = asyncio.run(AgentTools(fsc, save).persistent_acquire("query"))
    assert facts == ["Zebra", "Apple", "Book"]
    assert text.endswith("Zebra; Apple; Book")
    assert store.search.await_args.kwargs["limit"] == 5
    store.search.return_value = []
    assert asyncio.run(save.filter_vector("query")) == []


def test_holiday_archive_round_trip_and_temporary_overrides(monkeypatch) -> None:
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        monkeypatch.setattr(DatabaseUtils, "SessionData", async_sessionmaker(engine, expire_on_commit=False))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)

            fsc = FullSocketsContainer()
            fsc.maica_settings.verification.user_id = 1
            fsc.vector_pool = FakeVectorStore()
            fsc.embedding_conn = FakeEmbeddingConnection()
            upload = ShortConnHandler._sf_m.model_validate_json(
                '{"access_token":"test","chat_session":1,"content":{"_mas_d25_spent_d25":false,'
                '"_mas_history_archives":{"2025":{"d25.actions.spent_d25":true}}}}'
            )
            saved = SessionPersistent(upload.chat_session, fsc)
            saved.load(upload.content)
            await saved.to_db(skip_sync=True)
            await saved.to_vector()

            active = SessionPersistent(1, fsc)
            active.content_temp = {"_mas_d25_spent_d25": True}
            candidates = await active._candidate_documents("圣诞节", None)
            assert {s for s in candidates if "圣诞节" in s} == {
                "莫妮卡与{player_name}最近一起过了圣诞节.",
                "莫妮卡与{player_name}一起过了2次圣诞节.",
            }
            indexed = await active.filter_vector("圣诞节", topk=100)
            assert {s for s in indexed if "圣诞节" in s} == {"莫妮卡与{player_name}一起过了1次圣诞节."}
            assert active.content == upload.content

            other = SessionPersistent(2, fsc)
            assert await other._candidate_documents("圣诞节", None) == []
            other.content_temp = {"_mas_d25_spent_d25": True}
            assert await other._candidate_documents("圣诞节", None) == ["莫妮卡与{player_name}最近一起过了圣诞节."]
            assert await other.filter_vector("圣诞节") == []
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_vector_search_does_not_repopulate_deleted_empty_archive() -> None:
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        old_factory = DatabaseUtils.SessionData
        DatabaseUtils.SessionData = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)

            store = FakeVectorStore()
            embedding = FakeEmbeddingConnection()
            fsc = FullSocketsContainer()
            fsc.maica_settings.verification.user_id = 1
            fsc.maica_settings.temp.chat_session = 1
            fsc.vector_pool = store
            fsc.embedding_conn = embedding
            persistent = SessionPersistent(session_num=1, fsc=fsc)
            persistent.load({})
            await persistent.to_db(skip_sync=True)
            await store.cross_insert(
                embedding,
                ["stale vector"],
                user_id=1,
                chat_session_num=1,
            )

            assert await persistent.filter_vector("query") == []
            async with DatabaseUtils.SessionData() as dbs:
                refs = (await dbs.scalars(sqlalchemy.select(SqlVectorReference))).all()

            assert refs == []
            assert store.vectors == {}
        finally:
            DatabaseUtils.SessionData = old_factory
            await engine.dispose()

    asyncio.run(scenario())
