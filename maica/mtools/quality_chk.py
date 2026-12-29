from pydantic import Field

from maica.maica_utils import *

_Bt = BilingualText

async def quality_chk(
    org_session: MaicaSession,
    fsc: FullSocketsContainer,
    full_session: bool = False,
) -> tuple[bool, float]:
    """Quality checking, used in two functions up to now: gen_quality_chk and trim_quality_chk."""
    conn = fsc.mnerve_conn
    if not conn:
        return True, 0.1

    response_or_session = "response" if not full_session else "session"

    sync_messenger(info=f"Checking {response_or_session} quality...", type=MsgType.DEBUG)
    session = MaicaSession()
    target_lang = fsc.maica_settings.basic.target_lang

    if full_session:
        messages_j = [item.utilize(text_only=True) for item in org_session if item.role in ("user", "assistant")]
        instruction = _Bt(
            "请综合整段对话中 `assistant` 的所有回答, 判断其整体表现是否合理.",
            "Assess the overall quality of the `assistant`'s replies across the entire conversation.",
        )
    else:
        messages_j = org_session.utilize(text_only=True)[-4:]
        instruction = _Bt(
            "请据此检查 `assistant` 的回答质量.",
            "Please check the quality of `assistant`'s response accordingly.",
        )
    query = "\n".join(f"{i['role']}: {i['content']}" for i in messages_j)

    class QualityCheckResult(GenCorrectionModel):
        reasonability: bool = Field(
            description="输出是否合理." if target_lang == 'zh' else "If output is reasonable."
        )
        confidence: float = Field(
            description="你决策的置信度." if target_lang == 'zh' else "The confidence of your decision.",
            ge=0.0,
            le=1.0,
        )
        _default_resp = {
            "reasonability": True,
            "confidence": 0.1,
        }

    system = MaicaSessionItem(
        "system",
        agents_md() + _Bt(
            """\
你会收到用户 (`user`) 与核心模型 (`assistant`) 的对话记录. 你需要判断核心模型的表现合理性.

- 以下行为是合理的: 输出自然语言, 输出人类性质内容, 进行亲密互动, 使用中括号标记的占位符.
- 以下行为是不合理的: 列表或使用markdown, 输出陌生语气内容, 输出错误混乱的内容, 输出重复的内容, 输出错误语言等.
""",
"""\
You will receive a transcript between the player (`user`) and the core model (`assistant`). Your task is to determine the rationality of core model's behavior.

- These behaviors are reasonable: natural way of expressing, humanly speaking, affectionate interactions, using placeholders in square brackets.
- These behaviors are unreasonable: listing or using markdown, stranger-like reply, corrupted or wrong reply, repetitive reply, reply in wrong languages, etc.
"""
        ) + instruction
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
        "text": pyd_to_openai(QualityCheckResult)
    }

    resp = await conn.make_completion(**completion_args)
    detection_result = QualityCheckResult.model_validate_json(resp.output_text)

    res = detection_result.reasonability
    cfd = detection_result.confidence

    sync_messenger(info=f"Finished processing quality_chk to {response_or_session}. Reasonability: {res}, confidence: {cfd}", type=MsgType.PRIM_LOG)
    return res, cfd
