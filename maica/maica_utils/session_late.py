"""
Import layer 4.2
"""
from __future__ import annotations

import asyncio
import orjson
import datetime

from typing import *
from enum import StrEnum
from math import ceil
from pydantic import Field, WithJsonSchema
from random import sample
from dateutil.relativedelta import relativedelta
from .gcm import GenCorrectionModel
from .maica_utils import *
from .chat_session import *

if TYPE_CHECKING:
    from maica.maica_utils import FullSocketsContainer

_Bt = BilingualText

class SessionPersistentLlmMixin():

    session_num: int
    fsc: FullSocketsContainer
    content: dict
    content_temp: dict


    async def to_vector(
        self,
        _data: Optional[list] = None,
        target_lang: Optional[TargetLangType] = None,
    ):
        """As said, to milvus. Milvus is not considered persistent storage so only write."""
        vector_pool = self.fsc.vector_pool
        if not self.fsc.is_vector_ready:
            return
        user_id = self.fsc.maica_settings.verification.user_id
        session_num = self.session_num

        await vector_pool.cross_insert(
            embedding_conn=self.fsc.embedding_conn,
            data = _data if _data is not None else self.form_info(target_lang=target_lang),
            user_id=user_id,
            chat_session_num=session_num,
        )


    async def _sync_vectors_from_db(self):
        """Rebuild this scope's vector references from the persisted archive."""
        await self.from_db()

        target_lang = self.read_key("target_lang", where="pers") or self.fsc.maica_settings.basic.target_lang
        data = self.form_info(
            where="pers",
            target_lang=target_lang,
        ) if self.content else []
        await self.to_vector(_data=data, target_lang=target_lang)


    async def filter_vector(self, query: str, topk: int = 5) -> list[str]:
        """Basically further wrapped embed_search. Also keeps order now."""
        vector_pool = self.fsc.vector_pool
        if not self.fsc.is_vector_ready or not self.fsc.maica_settings.basic.savefile_access:
            return []

        user_id = self.fsc.maica_settings.verification.user_id
        session_num = self.session_num

        await self._sync_vectors_from_db()

        return await vector_pool.embed_search(
            embedding_conn=self.fsc.embedding_conn,
            data=[query],
            user_id=user_id,
            chat_session_num=session_num,
            topk=topk,
        )

    async def _candidate_documents(self, query: str, documents: Iterable[str] | None) -> list[str]:
        """Used in reranker & llm impl."""
        # Behavior inherit. Only initiatively get rag result if no docs provided
        if documents is not None:
            return list(documents)
        # And if no rag at all, fall back to complete scan as described
        if not self.fsc.is_vector_ready:
            return list(self.form_info())

        hits = await self.filter_vector(query, 10)
        if not self.content_temp:
            return hits
        # Here we replace nums with correct sums. See session_early
        merged = self._merge_temp_info(set(hits))
        # Keep surviving hits in rank order, then append unranked temporary facts.
        return [hit for hit in hits if hit in merged] + sorted(merged.difference(hits))


    async def filter_reranker(self, query: str, documents: Iterable[str] | None = None, topk: int = 2) -> list:
        """More precisely filter results, suggest using filter_vector first."""
        reranking_conn = self.fsc.reranking_conn
        if not self.fsc.is_reranking_ready:
            return []

        documents = await self._candidate_documents(query, documents)

        if not documents:
            return []

        reranking_params = {
            "query": query,
            "documents": documents,
            "top_n": topk,
        }

        resp = await reranking_conn.make_reranking(**reranking_params)

        cfd_min = 0.5
        res_list = []

        _relevances = []
        for i in resp["results"]:
            _relevances.append(i["relevance_score"])
            if i["relevance_score"] >= cfd_min:
                res_list.append(i["document"]["text"])

        sync_messenger(info=f"Reranking found {len(_relevances)} results" + (f", distance range {min(_relevances)}~{max(_relevances)}" if _relevances else ""), type=MsgType.DEBUG)
        sync_messenger(info=f"{len(res_list)} results adopted", type=MsgType.DEBUG)

        return res_list


    async def filter_llm(self, query: str, documents: Iterable[str] | None = None, topk: int = 3) -> list:
        """Traditional MFocus sfe implementation."""
        session = MaicaSession()
        target_lang = self.fsc.maica_settings.basic.target_lang
        user_id = self.fsc.maica_settings.verification.user_id
        session_num = self.fsc.maica_settings.temp.chat_session
        conn = self.fsc.mnerve_conn or self.fsc.mfocus_conn

        documents = await self._candidate_documents(query, documents)

        if not documents:
            return []

        if TYPE_CHECKING:
            type DocEnum = str
        else:
            DocEnum = StrEnum(
                f"DocEnum_{user_id}_{session_num}",
                {
                    k: k for k
                    in documents
                }
            )

        class PersSelectionResults(GenCorrectionModel):
            items: list[DocEnum] = Field(
                min_length=0,
                max_length=topk,
                description=f"0到{topk}个最相关的条目, 原样输出." if target_lang == 'zh' else f"0 ~ {topk} most relevant items, output as-is."
            )
            _default_resp = {
                "items": []
            }

        system = MaicaSessionItem(
            "system",
            agents_md() + _Bt(
f"""\
从信息中查找与问题最相关的条目.
你应选择0到{topk}条互不重复的条目, 并原样输出.
如果没有任何条目与问题相关, 你可以输出空值.\
""",
f"""\
Find the most relevant items with the query from provided information.
You should choose 0 ~ {topk} unique items and output them as-is.
If none of the information is relevant with query, you can output empty.\
"""
            ),
        )
        session.append(system)

        user_query = MaicaSessionItem(
            "user",
            query,
            target_lang=target_lang,
        )
        session.append(user_query)

        completion_args = {
            "input": session.utilize(
                manual_prompt=True,
                ignore_additions=True,
            ),
            "text": pyd_to_openai(PersSelectionResults)
        }

        resp = await conn.make_completion(**completion_args)
        selection_result = PersSelectionResults.model_validate_json(resp.output_text)

        return selection_result.items
    

def _format_switch_choices(choices: list[str]) -> str:
    """Use compact lists, falling back to quoted values for ambiguous boundaries."""
    if not choices or any(
        "," in item or not item.isprintable() or item != item.strip()
        for item in choices
    ):
        return orjson.dumps(choices).decode()
    return ", ".join(choices)


class SessionTriggerLlmMixin():

    session_num: int
    fsc: FullSocketsContainer
    content: list
    content_temp: list


    async def predict_trigger(self, query: str) -> tuple[bool, str | None]:
        """Check for an action request and select a tool by name without invoking it."""
        session = MaicaSession()
        target_lang = self.fsc.maica_settings.basic.target_lang
        conn = self.fsc.mnerve_conn or self.fsc.mfocus_conn

        # Keep all capabilities together so long clothing lists do not bury other tools.
        names = []
        actions = []
        options = []
        for tr in self._get_triggers():
            description, choices = tr.to_descr()
            if description is None:
                continue
            names.append(tr.name)
            label = " ".join(to_str(description, target_lang).split())
            actions.append(f"- `{tr.name}` {label}")
            if choices is not None:
                options.append(f"- `{tr.name}` {_format_switch_choices(choices)}")

        if not names:
            return False, None

        operation_schema = WithJsonSchema({"type": ["string", "null"], "enum": [*names, None]})

        class TrigSelectionResults(GenCorrectionModel):
            requested: bool = Field(
                description="用户是否请求执行游戏操作." if target_lang == 'zh' else "Did the user request a game action?"
            )
            operation: Annotated[str | None, operation_schema] = Field(
                description="匹配的工具名, 无匹配时填 null." if target_lang == 'zh' else "Exact matching tool name, or null."
            )
            _default_resp = {
                "requested": False,
                "operation": None,
            }

        prompt = agents_md() + _Bt(
"""\
根据用户要求, 对提供的工具执行预检.
这些工具可在核心模型回复后代为执行游戏操作. 请仅根据本轮清单判断能否满足用户的请求.

- 用户没有请求操作时(如只说"晚安"), 填 `requested=false`, `operation=null`.
- 用户请求操作时填 `requested=true`, 即使没有可用工具. 问句也可以表达请求.
- 按目的匹配同义和口语表达, 操作对象和结果必须一致. 例如, 若有"帮助玩家离开游戏"的工具, 它能满足"帮我关一下游戏", 而"暂时离开"和"关闭电脑"是不同的操作.
- 用户指定物品时, 先核对该工具的可选项. 品类, 颜色和款式等条件必须由同一项满足, 不可拼凑或用近似项替代.
- 在 `operation` 中原样填写最匹配的工具名. 若没有对应工具, 或用户指定的选项或数值不可用, 填 `null`.

以下是本轮可用工具:
""",
"""\
Precheck provided tools according to user's query.
These tools can act on the core model's behalf after it replies. Consider only the tools listed for this turn.

- For conversation alone (e.g. "good night"), set `requested=false` and `operation=null`.
- Set `requested=true` for action requests, including polite questions, even if no tool fits.
- Match by intent, including synonyms. The target and outcome must both match. A tool for quitting the game can satisfy "Could you close the game?" Taking a short break and shutting down the computer are different actions.
- For a specific item, check the choices for that tool. A single choice must match all requested attributes such as type, color and style. Do not combine choices or substitute a similar item.
- Set `operation` to the exact name of the best matching tool. Use `null` if no tool fits or the requested choice or value is unavailable.

Available tools:
"""
        ) + "\n".join(actions)
        if options:
            prompt += _Bt("\n\n可选项:\n", "\n\nAvailable choices:\n") + "\n".join(options)
        session.append(MaicaSessionItem("system", prompt))

        user_query = MaicaSessionItem(
            "user",
            query,
            target_lang=target_lang,
        )
        session.append(user_query)

        completion_args = {
            "input": session.utilize(
                manual_prompt=True,
                ignore_additions=True,
            ),
            "text": pyd_to_openai(TrigSelectionResults)
        }

        resp = await conn.make_completion(**completion_args)
        selection_result = TrigSelectionResults.model_validate_json(resp.output_text)

        # Some providers only support JSON mode. Preserve a request even if its name is invalid.
        if not selection_result.requested or selection_result.operation not in names:
            return selection_result.requested, None
        return True, selection_result.operation
