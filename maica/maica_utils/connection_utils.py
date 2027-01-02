"""Import layer 3"""
from __future__ import annotations

import aiomysql
import aiosqlite
import pymilvus
import asyncio
import functools
import openai
import traceback
import json

from typing import *
from typing_extensions import deprecated
from openai import AsyncOpenAI, AsyncStream, HttpxBinaryResponseContent
from openai.types.responses import Response, ResponseStreamEvent
from openai.types.create_embedding_response import CreateEmbeddingResponse
from .gvars import *
from .maica_utils import *
from .setting_utils import *
from .fsc_early import *
from .locater import *
from .connection_mixin import MilvusSearchMixin
from .usage_utils import record_model_usage

def pkg_init_connection_utils():
    pass


class MilvusDbConnectionManager(AsyncCreator, MilvusSearchMixin):
    """The vector db. We write it here since it's still db."""

    db_type = 'milvus'


    def __init__(self, db, host, user, password, ro=False):
        self.db: str = db
        """Or shall we call it collection"""
        self.host = host
        """File or url"""
        self.user, self.password = user, password
        """Won't be used if Milvus lite"""
        self.ro = ro
        self.name = self.db
        self.pool: pymilvus.AsyncMilvusClient = None
        """It ain't pool, we just calling it one."""
        self._write_lock = asyncio.Lock()


    async def _ainit(self):
        """Initialize Milvus connection."""

        await self.close()
        self.pool = pymilvus.AsyncMilvusClient(
            uri=self.host,
            user=self.user,
            password=self.password,
        )

        try:
            await self.pool.load_collection(collection_name=self.db)
        except Exception as e:
            sync_messenger(info=f"{self.db} collection cannot be loaded: {str(e)}, this is only normal in migrations", type=MsgType.WARN)


    def __getattr__(self, k):
        return getattr(self.pool, k)


    async def close(self):
        """Close Milvus connection."""
        try:
            await self.pool.close()
        except Exception:...


class AiConnectionManager(AsyncCreator):
    """Maintain an AI connection so you don't have to."""


    def __init__(self, api_key, base_url, name='ai_conn', model: Union[int, str]=0, caps: Optional[List[Literal["completion", "embedding", "reranking", "speech"]]]=None):
        self.test = False
        self.api_key, self.base_url, self.name, self.model = api_key, base_url, name, model
        self.gen_kwargs = {}
        self.caps = caps or ["completion"]
        """Capabilities. I don't know if there're models can both generate and embed but to be safe."""


    async def _ainit(self):
        if not self.base_url:
            self.test = True
            self.client = None
            self.model_actual = "DISABLED"
            return
        
        else:
            await self.close()
            await self._connect()


    async def _connect(self):
        self.client = AsyncOpenAI(api_key=self.api_key, base_url=self.base_url)

        if isinstance(self.model, int):

            model_list = await self.client.models.list()
            models = model_list.data
            
            if not models:
                raise MaicaResponseError(f"{self.name} returned an empty model list")
            self.model_actual = models[0].id

        else:
            self.model_actual = self.model


    def default_params(self, **kwargs):
        """These params will always be applied to generations. Overwritten."""
        self.gen_kwargs = kwargs


    def completions_to_responses(self, **kwargs) -> dict[str, Any]:
        """Build the keyword arguments passed to ``responses.create``."""
        kwargs["model"] = self.model_actual
        mixed_exbody = self.gen_kwargs.get("extra_body", {}) | kwargs.get("extra_body", {})
        mixed_kwargs = self.gen_kwargs | kwargs
        mixed_kwargs["extra_body"] = mixed_exbody

        # Parameters unsupported by the Responses SDK are sent through extra_body.
        for lower_sampling_param in (
            "seed",
            "frequency_penalty",
            "presence_penalty",
        ):
            if lower_sampling_param in mixed_kwargs:
                mixed_kwargs["extra_body"][lower_sampling_param] = mixed_kwargs.pop(lower_sampling_param)

        if "max_tokens" in mixed_kwargs:
            mixed_kwargs["max_output_tokens"] = mixed_kwargs.pop("max_tokens")

        messages = mixed_kwargs.get("input")
        if (
            isinstance(messages, list)
            and messages
            and messages[0]["role"] == "system"
        ):
            messages = messages.copy()
            system = messages.pop(0)
            mixed_kwargs["input"] = messages
            mixed_kwargs["instructions"] = system["content"]

        return mixed_kwargs


    def completions_to_request_body(self, **kwargs) -> dict[str, Any]:
        """
        Build the JSON body ultimately sent to the Responses endpoint.
        Notice: This is a debugging function, not used normally.
        """
        request_kwargs = self.completions_to_responses(**kwargs)
        extra_body = request_kwargs.pop("extra_body", {})

        # These are OpenAI SDK request options rather than JSON body fields.
        for option_name in ("extra_headers", "extra_query", "timeout"):
            request_kwargs.pop(option_name, None)

        request_kwargs.update(extra_body)
        return request_kwargs


    async def _time_counter(self, delay=0):
        await asyncio.sleep(delay)
        time_elps = delay
        while True:
            await asyncio.sleep(5)
            time_elps += 5
            sync_messenger(info=f"A response from {self.model_actual} has delayed for over {time_elps}s", type=MsgType.WARN)


    async def make_completion(self, swallow: Union[bool, str]=False, **kwargs) -> Response | AsyncStream[ResponseStreamEvent]:
        """
        Makes completion with arguments.
        Be cautious that this method is implemented by responses.create instead of completion.create since v1.3.
        swallow: In case some cheap providers are unstable. str as default response.
        """
        if "completion" not in self.caps:
            raise MaicaResponseError("Connected model is not capable of completion")

        mixed_kwargs = self.completions_to_responses(**kwargs)

        # Uncomment to debug
        # print(json.dumps(mixed_kwargs, ensure_ascii=False))

        try:
            task_stream_resp = asyncio.create_task(self.client.responses.create(**mixed_kwargs))

            # If this is non-streaming task, we allow a longer delay before warning
            if mixed_kwargs.get("stream", False):
                delay = 0
            else:
                delay = 15
            task_time_counter = asyncio.create_task(self._time_counter(delay))

            await asyncio.wait_for(task_stream_resp, timeout=int(G.A.OPENAI_TIMEOUT) if G.A.OPENAI_TIMEOUT != '0' else None)

            resp = task_stream_resp.result()
            if not hasattr(resp, "__aiter__"):
                record_model_usage(self, resp)

        except openai.InternalServerError as oe:
            if not swallow:
                raise
            else:
                # Create a fake response
                fake_text = swallow if isinstance(swallow, str) else 'null'
                resp = FakeChatCompletion(fake_text)
                sync_messenger(info=f"Swallowed OpenAI api exception: {str(oe)}, returning default: {fake_text}")
                
        finally:
            task_time_counter.cancel()

        return resp


    @property
    def default_reasoning(self) -> Literal[False, True, None, "low", "medium", "high", "xhigh", "max", "ultra"] | str:
        """No evidence -> None, 'none' -> False."""
        if "completion" not in self.caps:
            raise CommonMaicaError("Only language generation models have reasoning prop")

        reasoning = chained_get(self.gen_kwargs, "reasoning", "effort")
        if reasoning is None:
            reasoning = chained_get(self.gen_kwargs, "extra_body", "thinking", "type")

        if reasoning in ("none", "disabled"):
            reasoning = False
        elif reasoning in ("enabled", ):
            reasoning = True
            
        return reasoning
    

    async def make_embedding(self, **kwargs) -> CreateEmbeddingResponse:
        """As above, just the embedding version."""
        if "embedding" not in self.caps:
            raise MaicaResponseError("Connected model is not capable of embedding")

        kwargs.update(
            {
                "model": self.model_actual,
                "dimensions": G.A.EMBEDDING_DIMS,
            }
        )
        mixed_exbody = {**self.gen_kwargs.get('extra_body', {}), **kwargs.get('extra_body', {})}
        mixed_kwargs = {**self.gen_kwargs, **kwargs}
        mixed_kwargs['extra_body'] = mixed_exbody

        task_resp = asyncio.create_task(self.client.embeddings.create(**mixed_kwargs))
        await asyncio.wait_for(task_resp, timeout=int(G.A.OPENAI_TIMEOUT) if G.A.OPENAI_TIMEOUT != '0' else None)
        resp = task_resp.result()
        record_model_usage(self, resp, input_only=True)

        return resp
    

    async def make_reranking(self, **kwargs) -> dict:
        """Generate reranking. This is acutally not OpenAI but VLLM standard."""
        if "reranking" not in self.caps:
            raise MaicaResponseError("Connected model is not capable of reranking")

        kwargs.update(
            {
                "model": self.model_actual
            }
        )
        mixed_exbody = {**self.gen_kwargs.get('extra_body', {}), **kwargs.get('extra_body', {})}
        mixed_kwargs = {**self.gen_kwargs, **kwargs}
        mixed_kwargs['extra_body'] = mixed_exbody

        task_resp = asyncio.create_task(
            self.client.post(
                "rerank",
                cast_to=dict[str, Any],
                body=mixed_kwargs,
            )
        )

        await asyncio.wait_for(task_resp, timeout=int(G.A.OPENAI_TIMEOUT) if G.A.OPENAI_TIMEOUT != '0' else None)
        resp = task_resp.result()
        record_model_usage(self, resp, input_only=True)

        return resp


    async def make_speech(self, **kwargs) -> HttpxBinaryResponseContent:
        """Generate TTS. Used by MTTS."""
        if "speech" not in self.caps:
            raise MaicaResponseError("Connected model is not capable of tts")
        
        kwargs.update(
            {
                "model": self.model_actual
            }
        )
        mixed_exbody = {**self.gen_kwargs.get('extra_body', {}), **kwargs.get('extra_body', {})}
        mixed_kwargs = {**self.gen_kwargs, **kwargs}
        mixed_kwargs['extra_body'] = mixed_exbody

        task_resp = asyncio.create_task(self.client.audio.speech.create(**mixed_kwargs))
        await asyncio.wait_for(task_resp, timeout=int(G.A.OPENAI_TIMEOUT) if G.A.OPENAI_TIMEOUT != '0' else None)
        resp = task_resp.result()

        return resp


    async def close(self):
        try:
            await self.client.close()
        except Exception:...


class ConnUtils():
    """Just a wrapping for functions."""

    @staticmethod
    async def vector_pool() -> MilvusDbConnectionManager | pymilvus.AsyncMilvusClient:
        if not G.A.MILVUS_ADDR:
            return None
        host = get_inner_path(G.A.MILVUS_ADDR) if ExplainUrl(G.A.MILVUS_ADDR).is_local else G.A.MILVUS_ADDR
        conn = await MilvusDbConnectionManager.async_create(
            db=G.A.MILVUS_COLL,
            host=host,
            user=G.A.MILVUS_USER,
            password=G.A.MILVUS_PASSWORD,
            ro=False
        )
        return conn

    @staticmethod
    async def mcore_conn():
        if not G.A.MCORE_ADDR:
            raise CriticalMaicaError("MAICA_MCORE_ADDR is required")
        conn = await AiConnectionManager.async_create(
            api_key=G.A.MCORE_KEY,
            base_url=G.A.MCORE_ADDR,
            name='mcore_conn',
            model=G.A.MCORE_CHOICE or 0,
        )
        conn.default_params(**json.loads(G.A.MCORE_EXTRA))
        return conn

    @staticmethod
    async def mfocus_conn():
        if not G.A.MFOCUS_ADDR:
            raise CriticalMaicaError("MAICA_MFOCUS_ADDR is required")
        conn = await AiConnectionManager.async_create(
            api_key=G.A.MFOCUS_KEY,
            base_url=G.A.MFOCUS_ADDR,
            name='mfocus_conn',
            model=G.A.MFOCUS_CHOICE or 0,
        )
        conn.default_params(**json.loads(G.A.MFOCUS_EXTRA))
        return conn

    @staticmethod
    async def mvista_conn():
        """Disable if no addr provided, or is_mcore_vl."""
        if G.A.MVISTA_ADDR and not is_mcore_vl():
            conn = await AiConnectionManager.async_create(
                api_key=G.A.MVISTA_KEY,
                base_url=G.A.MVISTA_ADDR,
                name='mvista_conn',
                model=G.A.MVISTA_CHOICE or 0,
            )
            conn.default_params(**json.loads(G.A.MVISTA_EXTRA))
            return conn
        else:
            return None

    @staticmethod
    async def mnerve_conn():
        """Disable if no addr provided."""
        if G.A.MNERVE_ADDR:
            conn = await AiConnectionManager.async_create(
                api_key=G.A.MNERVE_KEY,
                base_url=G.A.MNERVE_ADDR,
                name='mnerve_conn',
                model=G.A.MNERVE_CHOICE or 0,
            )
            conn.default_params(**json.loads(G.A.MNERVE_EXTRA))
            return conn
        else:
            return None

    @staticmethod
    async def embedding_conn():
        """Disable if no addr provided."""
        if G.A.EMBEDDING_ADDR:
            conn = await AiConnectionManager.async_create(
                api_key=G.A.EMBEDDING_KEY,
                base_url=G.A.EMBEDDING_ADDR,
                name='embedding_conn',
                model=G.A.EMBEDDING_CHOICE or 0,
                caps=["embedding"],
            )
            conn.default_params(**json.loads(G.A.EMBEDDING_EXTRA))
            return conn
        else:
            return None
        
    @staticmethod
    async def reranking_conn():
        """Disable if no addr provided."""
        if G.A.RERANKING_ADDR:
            conn = await AiConnectionManager.async_create(
                api_key=G.A.RERANKING_KEY,
                base_url=G.A.RERANKING_ADDR,
                name='reranking_conn',
                model=G.A.RERANKING_CHOICE or 0,
                caps=["reranking"],
            )
            conn.default_params(**json.loads(G.A.RERANKING_EXTRA))
            return conn
        else:
            return None

    @staticmethod
    async def mtts_conn():
        """This is designed for MTTSv2, since it's openai compatible."""
        if G.T.TTS_ADDR:
            conn = await AiConnectionManager.async_create(
                api_key=G.T.TTS_KEY,
                base_url=G.T.TTS_ADDR,
                name='mtts_conn',
                model=G.T.TTS_CHOICE or 0,
                caps=["speech"],
            )
            conn.default_params(**json.loads(G.T.TTS_EXTRA))
            return conn
        else:
            return None