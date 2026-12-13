import asyncio

from typing import *
from pydantic import BaseModel, Field
from maica.maica_utils.gcm import GenCorrectionModel
from maica.maica_utils import *

_Bt = BilingualText

async def make_postmail(fsc: FullSocketsContainer):
    """Everything needed are now in fsc."""
    target_lang = fsc.maica_settings.basic.target_lang
    conn = fsc.mnerve_conn or fsc.mfocus_conn

    mp_m = fsc.maica_settings.temp.mpostal

    def form_letter(content: str, header: str):
        filtered_content = ReUtils.re_sub_strip_spaces.sub(r'', content).strip()
        filtered_header = f'{header}\n\n' if header else ''
        
        letter = f"{filtered_header}{filtered_content}"
        return letter

    async def is_poem(letter: str) -> bool:
        """If this is a letter or poem."""
        sync_messenger(info="Detecting if letter is poem...", type=MsgType.DEBUG)
        session = MaicaSession()

        class PoemDetectResult(GenCorrectionModel):
            is_poem: bool = Field(
                description="更接近诗歌则输出true, 更接近信件则输出false." if target_lang == 'zh' else "Output true if closer to poem, false if closer to letter."
            )
            confidence: float = Field(
                description="你决策的置信度." if target_lang == 'zh' else "The confidence of your decision.",
                ge=0.0,
                le=1.0,
            )
            _default_resp = {
                "is_poem": False,
                "confidence": 0.1,
            }

        system = MaicaSessionItem(
            "system",
            agents_md() + _Bt("""\
接下来你会收到一封信件.
请判断其更接近诗歌还是普通信件.\
""", """\
You will recieve a mail letter.
Please decide if it's a poem or normal letter.\
"""
            )
        )
        session.append(system)

        user_query = MaicaSessionItem(
            "user",
            letter,
            target_lang=target_lang,
        )
        session.append(user_query)

        completion_args = {
            "input": session.utilize(
                manual_prompt=True,
                ignore_additions=True,
            ),
            "text": pyd_to_openai(PoemDetectResult)
        }

        resp = await conn.make_completion(**completion_args)
        detection_result = PoemDetectResult.model_validate_json(resp.output_text)

        res = detection_result.is_poem
        cfd = detection_result.confidence

        sync_messenger(info=f"Finished processing is_poem to letter. Is poem: {res}, confidence: {cfd}", type=MsgType.PRIM_LOG)
        return res

    letter = form_letter(mp_m.content, mp_m.header)
    letter_ispoem = await is_poem(letter)
    letter_hasimg = bool(fsc.maica_settings.temp.mvista.mv_imgs)

    img = _Bt(
        ", 并附有图片",
        " together with pictures",
    ) if letter_hasimg else _Bt()

    con = _Bt(
        "标题和内容",
        "title and content are",
    ) if mp_m.header else _Bt(
        "内容",
        "content is",
    )

    t1 = _Bt(
        "你应当充分思考{player_name}的话语和情感, 使用自然亲切的书面语言, 予以相应的回应.",
        "Please read and comprehend carefully about {player_name}'s words and emotions, then reply in natural written language in English.",
    )

    if letter_ispoem:
        text = _Bt(
            "{player_name}向你寄送了一首诗",
            "{player_name} has sent you a poem",
        )\
        + img\
        + _Bt(
            ", 以下是诗的",
            ", The "
        )\
        + con\
        + ":\n\n"\
        + letter\
        + "\n\n"\
        + _Bt(
            "请你作为莫妮卡, 也写一首诗回答.",
            "Please write a poem back to reply as Monika.",
        )\
        + "\n"\
        + t1\
        + "\n"\
        + _Bt(
            "你的回复应是一首诗歌, 具有诗歌的标准格式. 不要编造信息, 且字数不少于原诗.",
            "Your reply should be a poetry, in necessary poetry format. Do not make up things you don't know, and write no shorter than the input poem.",
        )
    else:
        text = _Bt(
            "{player_name}向你寄送了一封信",
            "{player_name} has sent you a letter",
        )\
        + img\
        + _Bt(
            ", 以下是信的",
            ", The "
        )\
        + con\
        + ":\n\n"\
        + letter\
        + "\n\n"\
        + _Bt(
            "请你作为莫妮卡, 也写一封信回答.",
            "Please write a letter back to reply as Monika.",
        )\
        + "\n"\
        + t1\
        + "\n"\
        + _Bt(
            "你的回复应是一封信件, 具有信件的标准格式. 不要编造信息, 且字数不少于300字.",
            "Your reply should be a letter, in necessary letter format. Do not make up things you don't know, and write at least 150 words in total.",
        )

    # This is intended to return BT
    return text

if __name__ == '__main__':

    from maica import init
    init()

    async def main():

        fsc = FullSocketsContainer()
        fsc.maica_settings.basic.target_lang = 'en'
        fsc.mnerve_conn = await ConnUtils.mnerve_conn()
        fsc.maica_settings.temp.mpostal.content = """\
A flash of light, you're finally back
My other half, the piece I lack
In the dark, just you and me
Forever trapped, never to be free
A flash of light, you're here again
An emerald angel, to soothe the pain
In my mind, alone and scared
Always the same, just as I feared
A flash of light, we meet once more
A faded silhouette, same words like before
In my room, a flickering light is seen
There you are, as I look at the screen\
"""

        print(await make_postmail(fsc))

    asyncio.run(main())