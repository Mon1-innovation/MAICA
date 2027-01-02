import asyncio
import datetime
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from quart import Quart
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from maica import common_schedule
from maica.initializer.migrations import migration_8
from maica.maica_http import ShortConnHandler
from maica.maica_utils import (
    AiConnectionManager, DatabaseUtils, FullSocketsContainer, G, MaicaInternetWarning,
    SqlBaseData, WsQueryConfig, llm_request, read_usage, record_usage, session_mgr, usage_scope, usage_utils,
)
from maica.maica_ws import WsCoroutine
from maica.mfocus import agent_modules
from maica.mtools import mspire


@asynccontextmanager
async def usage_database(monkeypatch, database=":memory:"):
    engine = create_async_engine(f"sqlite+aiosqlite:///{database}", connect_args={"timeout": 30})
    monkeypatch.setattr(DatabaseUtils, "engine_data", engine)
    monkeypatch.setattr(DatabaseUtils, "SessionData", async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(G.A, "OPENAI_TIMEOUT", "0")
    try:
        await migration_8.migrate()
        yield
    finally:
        await engine.dispose()


def test_concurrent_requests_add_counters_and_isolate_users(monkeypatch, tmp_path):
    warnings = Mock()
    monkeypatch.setattr(usage_utils, "sync_messenger", warnings)

    async def tool():
        await asyncio.sleep(0)
        record_usage("mfocus", "search_internet", success=1)

    async def request(user_id):
        async with usage_scope(user_id):
            await asyncio.gather(tool(), tool())
            record_usage("mcore_conn", "model", input_tokens=4)
        record_usage("mcore_conn", "model", input_tokens=100)

    async def scenario():
        # In-memory SQLite shares one connection. Returning it to the pool can
        # roll back another session's pending write. Use independent connections.
        async with usage_database(monkeypatch, tmp_path / "usage.db"):
            await asyncio.gather(*(request(i) for i in [7] * 8 + [8]))
            warnings.assert_not_called()
            await migration_8.migrate()  # Re-running the migration preserves data.
            assert await read_usage(7) == {
                ("mfocus", "search_internet", "success"): 16,
                ("mcore_conn", "model", "input_tokens"): 32,
            }
            assert await read_usage(8) == {
                ("mfocus", "search_internet", "success"): 2,
                ("mcore_conn", "model", "input_tokens"): 4,
            }

    asyncio.run(scenario())


def test_server_midnight_and_retention_including_today(monkeypatch):
    today = datetime.date(2026, 5, 2)
    yesterday = today - datetime.timedelta(days=1)
    old = today - datetime.timedelta(days=2)
    now = old
    clock = SimpleNamespace(date=SimpleNamespace(today=lambda: now), timedelta=datetime.timedelta)
    monkeypatch.setattr(usage_utils, "datetime", clock)
    monkeypatch.setattr(common_schedule, "datetime", clock)
    scheduler = object.__new__(common_schedule.CommonScheduler)

    async def scenario():
        nonlocal now
        async with usage_database(monkeypatch):
            async with usage_scope(7):
                for now in (old, yesterday, today):
                    record_usage("mspire", "search_wiki", success=1)

            monkeypatch.setattr(G.A, "KEEP_USAGE", "0")
            await scheduler.rotate_usage()
            assert await read_usage(7, old) == {("mspire", "search_wiki", "success"): 1}
            monkeypatch.setattr(G.A, "KEEP_USAGE", "2")
            await scheduler.rotate_usage()
            assert not await read_usage(7, old)
            assert await read_usage(7, yesterday) == await read_usage(7) == {("mspire", "search_wiki", "success"): 1}

    asyncio.run(scenario())


def test_usage_write_failure_does_not_replace_the_request_error(monkeypatch):
    messages = []
    monkeypatch.setattr(usage_utils, "_write_usage", AsyncMock(side_effect=RuntimeError("database unavailable")))
    monkeypatch.setattr(usage_utils, "sync_messenger", lambda **kwargs: messages.append(kwargs))

    async def scenario():
        with pytest.raises(ValueError, match="request failed"):
            async with usage_scope(7):
                record_usage("mspire", "search_wiki", failure=1)
                raise ValueError("request failed")
        assert "database unavailable" in messages[0]["info"]

    asyncio.run(scenario())


def model_connection(name, **methods):
    conn = AiConnectionManager("key", "https://example.invalid", name, caps=["completion", "embedding", "reranking"])
    conn.model_actual = "configured"
    conn.client = SimpleNamespace(**methods)
    return conn


def test_websocket_generation_and_http_embeddings_bind_verified_users(monkeypatch):
    monkeypatch.setattr(G.A, "CENSOR_QUERY", "0")
    monkeypatch.setattr(session_mgr, "_sessions_index", {key: {} for key in session_mgr._sessions_index})
    fsc = FullSocketsContainer()
    fsc.messenger = AsyncMock()
    fsc.maica_settings.verification.user_id = 7
    fsc.maica_settings.verification.username = "test"
    fsc.maica_settings.update_settings(
        enable_mf=False, enable_mt=False, stream_output=False, savefile_access=False, mf_const_tools=0,
    )
    reply = SimpleNamespace(output=[], usage={"input_tokens": 10, "output_tokens": 1})
    fsc.mcore_conn = model_connection("mcore_conn", responses=SimpleNamespace(create=AsyncMock(return_value=reply)))
    query = WsQueryConfig(type="query", chat_session=0, query="hello")

    async def cross_insert(embedding_conn, **kwargs):
        await embedding_conn.make_embedding(input=["example"])

    handler = object.__new__(ShortConnHandler)
    handler.val = False
    handler.fsc = FullSocketsContainer()
    handler.settings = handler.fsc.maica_settings
    handler.settings.verification.user_id = 8
    handler.fsc.vector_pool = SimpleNamespace(cross_insert=cross_insert)
    handler.fsc.embedding_conn = model_connection("embedding_conn", embeddings=SimpleNamespace(
        create=AsyncMock(return_value={"usage": {"prompt_tokens": 5}}),
    ))
    app = Quart(__name__)
    app.add_url_rule("/savefile", methods=["POST"], view_func=handler.upload_savefile)

    async def scenario():
        async with usage_database(monkeypatch):
            async with DatabaseUtils.engine_data.begin() as conn:
                await conn.run_sync(SqlBaseData.metadata.create_all)
            await WsCoroutine(fsc).generate_response(query)
            result = await app.test_client().post("/savefile", json={"access_token": "test", "content": {}})
            assert result.status_code == 200
            assert await read_usage(7) == {
                ("mcore_conn", "configured", "input_tokens"): 10,
                ("mcore_conn", "configured", "output_tokens"): 1,
            }
            assert await read_usage(8) == {("embedding_conn", "configured", "input_tokens"): 5}

    asyncio.run(scenario())


def test_model_usage_covers_sdk_objects_dicts_and_optional_models(monkeypatch):
    response = SimpleNamespace(
        model="resolved", output=[],
        usage=SimpleNamespace(
            input_tokens=12, input_tokens_details=SimpleNamespace(cached_tokens=9),
            output_tokens=8, output_tokens_details=SimpleNamespace(reasoning_tokens=5),
        ),
    )
    core = model_connection("mcore_conn", responses=SimpleNamespace(create=AsyncMock(return_value=response)))
    embed = model_connection("embedding_conn", embeddings=SimpleNamespace(
        create=AsyncMock(return_value=SimpleNamespace(usage=SimpleNamespace(prompt_tokens=14))),
    ))
    rerank = model_connection("reranking_conn", post=AsyncMock(return_value={"usage": {"total_tokens": 21}}))

    async def scenario():
        async with usage_database(monkeypatch):
            await core.make_completion(input="no user")
            async with usage_scope(7):
                async with llm_request(core, input="hello") as (task, *_):
                    await task
                await embed.make_embedding(input=["query"])
                await rerank.make_reranking(query="q", documents=["d"])
            assert await read_usage(7) == {
                ("mcore_conn", "resolved", "input_tokens"): 3,
                ("mcore_conn", "resolved", "cached_input_tokens"): 9,
                ("mcore_conn", "resolved", "output_tokens"): 8,
                ("mcore_conn", "resolved", "reasoning_tokens"): 5,
                ("embedding_conn", "configured", "input_tokens"): 14,
                ("reranking_conn", "configured", "input_tokens"): 21,
            }

    asyncio.run(scenario())


@pytest.mark.parametrize("end", ["response.completed", "response.incomplete", "response.failed"])
def test_stream_uses_final_actual_counts_once(monkeypatch, end):
    async def stream():
        yield {"type": "response.in_progress", "response": {"usage": {"input_tokens": 3}}}
        yield {"type": "response.output_text.delta", "delta": "text"}
        yield {"type": end, "response": {"usage": {
            "prompt_tokens": 20, "prompt_cache_hit_tokens": 5, "completion_tokens": 7,
        }}}

    async def scenario():
        async with usage_database(monkeypatch):
            conn = model_connection("mfocus_conn", responses=SimpleNamespace(create=AsyncMock(return_value=stream())))
            async with usage_scope(7):
                async with llm_request(conn, input="hello", stream=True) as (_, _, content, _):
                    assert [chunk async for chunk in content] == ["text"]
            assert await read_usage(7) == {
                ("mfocus_conn", "configured", "input_tokens"): 15,
                ("mfocus_conn", "configured", "cached_input_tokens"): 5,
                ("mfocus_conn", "configured", "output_tokens"): 7,
            }

    asyncio.run(scenario())


def test_cancelled_stream_estimates_missing_tokens_and_preserves_cancellation(monkeypatch):
    async def stream():
        yield {"type": "response.reasoning_text.delta", "delta": "123"}
        yield {"type": "response.function_call_arguments.delta", "delta": "456"}
        yield {"type": "response.output_text.delta", "delta": "字"}
        await asyncio.Event().wait()

    async def scenario():
        async with usage_database(monkeypatch):
            conn = model_connection("mfocus_conn", responses=SimpleNamespace(create=AsyncMock(return_value=stream())))
            async with usage_scope(7):
                async with llm_request(conn, input="hello", stream=True) as (task, _, content, _):
                    assert await anext(content) == "字"
                assert task.cancelled()
            counts = await read_usage(7)
            assert counts == {
                ("mfocus_conn", "configured", "estimated_input_tokens"): 3,
                ("mfocus_conn", "configured", "estimated_output_tokens"): 3,
                ("mfocus_conn", "configured", "missing_usage"): 1,
            }

    asyncio.run(scenario())


def test_interrupted_tool_stream_estimates_only_missing_output(monkeypatch):
    async def stream():
        yield {"type": "response.in_progress", "response": {"usage": {"input_tokens": 8}}}
        yield {"type": "response.output_item.done", "item": {
            "type": "function_call", "status": "completed", "call_id": "call", "name": "tool", "arguments": "{}",
        }}
        await asyncio.Event().wait()

    async def scenario():
        async with usage_database(monkeypatch):
            conn = model_connection("mfocus_conn", responses=SimpleNamespace(create=AsyncMock(return_value=stream())))
            async with usage_scope(7):
                async with llm_request(conn, input="hello", stream=True) as (_, _, _, tools):
                    assert (await anext(tools)).name == "tool"
            assert await read_usage(7) == {
                ("mfocus_conn", "configured", "input_tokens"): 8,
                ("mfocus_conn", "configured", "estimated_output_tokens"): 2,
            }

    asyncio.run(scenario())


def test_mfocus_counts_selected_tools_by_result_even_when_request_fails(monkeypatch):
    fsc = FullSocketsContainer()
    fsc.messenger = AsyncMock()
    tools = agent_modules.AgentTools(fsc, SimpleNamespace(read_key=lambda key: None))
    weather = SimpleNamespace(to_friendly=lambda lang: "sunny")
    monkeypatch.setattr(agent_modules, "weather_api_get", AsyncMock(return_value=weather))
    monkeypatch.setattr(agent_modules, "internet_search", AsyncMock(side_effect=[["hit"], [], RuntimeError("offline")]))

    async def scenario():
        async with usage_database(monkeypatch):
            with pytest.raises(RuntimeError, match="offline"):
                async with usage_scope(7):
                    await tools.call("time_acquire")
                    await tools.call("weather_acquire", const=True)
                    await tools.call("weather_acquire", location="Wuhan")
                    for _ in range(3):
                        await tools.call("search_internet", query="query")
            assert await read_usage(7) == {
                ("mfocus", "weather_acquire", "success"): 1,
                ("mfocus", "weather_acquire", "failure"): 1,
                ("mfocus", "search_internet", "success"): 1,
                ("mfocus", "search_internet", "failure"): 2,
            }

    asyncio.run(scenario())


@pytest.mark.parametrize(("mode", "successes"), [
    ("precise_page", 1), ("fuzzy_page", 2), ("in_precise_category", 2),
    ("in_fuzzy_category", 3), ("in_fuzzy_all", 2),
])
def test_mspire_counts_initial_search_category_and_page(monkeypatch, mode, successes):
    fsc = FullSocketsContainer()
    fsc.messenger = AsyncMock()
    ms = fsc.maica_settings.temp.mspire
    ms.type = mode
    ms.title = ["example"]
    monkeypatch.setattr(G.A, "CENSOR_MSPIRE", "0")
    page = SimpleNamespace(title="page", ns=mspire.Namespace.MAIN)

    class Wiki:
        async def search(self, query, ns, limit):
            pages = {} if mode == "in_fuzzy_all" and ns == mspire.Namespace.CATEGORY else {"page": page}
            return SimpleNamespace(pages=pages)

        def page(self, title):
            return self

        @property
        async def categorymembers(self):
            return {"page": page}

        async def exists(self):
            return True

        @property
        async def summary(self):
            return "A page."

        @property
        async def sections(self):
            return []

    async def scenario():
        async with usage_database(monkeypatch):
            async with usage_scope(7):
                await mspire._fetch_ms_meta(fsc, Wiki(), "en", ms)
            assert await read_usage(7) == {("mspire", "search_wiki", "success"): successes}

    asyncio.run(scenario())


def test_mspire_no_matches_count_as_failures(monkeypatch):
    fsc = FullSocketsContainer()
    fsc.messenger = AsyncMock()
    ms = fsc.maica_settings.temp.mspire
    wiki = SimpleNamespace(search=AsyncMock(return_value=SimpleNamespace(pages={})))

    async def scenario():
        async with usage_database(monkeypatch):
            async with usage_scope(7):
                for mode in ("fuzzy_page", "in_fuzzy_category", "in_fuzzy_all"):
                    ms.type = mode
                    with pytest.raises(MaicaInternetWarning):
                        await mspire._fetch_ms_meta(fsc, wiki, "en", ms)
            assert await read_usage(7) == {("mspire", "search_wiki", "failure"): 3}

    asyncio.run(scenario())
