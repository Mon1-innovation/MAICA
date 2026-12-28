"""This cannot be integrated into chat_session since it involves sessions too."""

from typing import *
from pydantic import Field

from maica.maica_utils import (
    BilingualText,
    FullSocketsContainer,
    GenCorrectionModel,
    MaicaSession,
    MaicaSessionItem,
    MsgType,
    TargetLangType,
    agents_md,
    pyd_to_openai,
    sync_messenger,
)
from maica.maica_utils.output_limits import MEMORY_CONCL_LIMIT

_Bt = BilingualText


def _prepare_conclusion(text: str | None, target_lang: TargetLangType, *, generated: bool) -> str | None:
    text = (text or "").strip()
    if not text:
        return None
    return MEMORY_CONCL_LIMIT.truncate(text.replace("[player]", "{player_name}"), target_lang, generated=generated)


async def memory_concl(arc_session: MaicaSession, fsc: FullSocketsContainer) -> str | None:
    """Summarize the archived rounds, retaining bounded prior memory if needed. A 'dynamically diluted sliding context window'."""
    if not arc_session:
        return None

    target_lang = fsc.maica_settings.basic.target_lang
    prior_memory = _prepare_conclusion(arc_session[0].context.memory_concl, target_lang, generated=False)
    # A repeated reset may leave only the system item. Reuse its summary without a model call.
    if len(arc_session) == 1:
        return prior_memory

    sync_messenger(info="Concluding session content...", type=MsgType.DEBUG)
    session = MaicaSession()

    conn = fsc.mnerve_conn or fsc.mfocus_conn
    
    messages_j = arc_session.utilize(
        text_only=True,
    )
    messages_j.pop(0)

    query = "\n".join(
        [
            f"{i['role']}: {i['content']}"
            for i in messages_j
        ]
    )
    if prior_memory:
        query = prior_memory + "\n" + query

    class MemoryConclusionResult(GenCorrectionModel):
        conclusion: Optional[Annotated[str, MEMORY_CONCL_LIMIT.schema(target_lang)]] = Field(
            description="你的总结, 应在300字以内." if target_lang == 'zh' else "Your conclusion, must below 150 words."
        )
        _default_resp = {
            "conclusion": None,
        }

    system = MaicaSessionItem(
        "system",
        agents_md() + _Bt(
"""\
你接下来会收到一段对话. 请对这段对话作出简明客观的总结, 以类似'在此前的对话中'的方式开头.
如果对话包含更早以前的总结, 根据实际情况和长度限制, 选择性地保留和丢弃.
可忽略错乱, 异常或难以理解的内容(如有). 如果对话最终缺少可以总结的内容, 你可以输出null.
""",
"""\
You will recieve rounds of conversation. Please write a concise, objective summary of the conversation, starting with a phrase like 'In prior conversations'.
If there is an earlier summary, keep only the information that is still relevant, and mind the length limit.
Ignore corrupted or incomprehensible passages (if exist). If there is nothing to summarize, you can return null.
"""
        )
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
        "text": pyd_to_openai(MemoryConclusionResult)
    }

    resp = await conn.make_completion(**completion_args)
    conclusion_result = MemoryConclusionResult.model_validate_json(resp.output_text)

    conclusion = _prepare_conclusion(conclusion_result.conclusion, target_lang, generated=True) or prior_memory

    sync_messenger(info=f"Finished processing memory_concl to session. Conclusion: {conclusion}", type=MsgType.PRIM_LOG)
    return conclusion
