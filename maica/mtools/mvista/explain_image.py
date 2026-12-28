import asyncio

from typing import *
from pydantic import BaseModel, Field
from maica.maica_utils.gcm import GenCorrectionModel
from maica.maica_utils.output_limits import OBSERVATION_LIMIT
from maica.maica_utils import *

_Bt = BilingualText

async def query_vlm(fsc: FullSocketsContainer, query: str, img_list: list[str]):
    """Ask the vlm about imgs provided. Only used if not is_mcore_vl."""
    session = MaicaSession()
    target_lang = fsc.maica_settings.basic.target_lang
    conn = fsc.mvista_conn

    if len(img_list) > int(G.A.KEEP_MVISTA):
        raise MaicaInputWarning(f"{G.A.KEEP_MVISTA} images at most per query")

    class VistaSearchConcl(GenCorrectionModel):
        reply: Optional[Annotated[str, OBSERVATION_LIMIT.schema(target_lang)]] = Field(
            description="你的回答, 应是一个单行自然句." if target_lang == 'zh' else "Your reply, should be a single line of nature sentence."
        )
        _default_resp = {
            "reply": None,
        }

    system = MaicaSessionItem(
        "system",
        agents_md() + _Bt("""\
你接下来会收到一到数张图片和一个问题.
你应根据问题和图片中的内容, 以一个简洁客观的自然句作出回答.
如果没有任何图片与问题相关, 你可以输出null.\
""",
"""\
You will recieve one or several images and a query.
According to the images, answer briefly and objectively in a concise natural sentence.
If none of the images is relevant with query, you can return null.\
"""
        )
    )
    session.append(system)

    user_query = MaicaSessionItem(
        "user",
        query,
        target_lang=target_lang,
        context={
            "image_urls": img_list
        },
    )
    session.append(user_query)

    completion_args = {
        "input": session.utilize(
            text_only=False,
            manual_prompt=True,
            ignore_additions=True,
        ),
        "text": pyd_to_openai(VistaSearchConcl)
    }

    resp = await conn.make_completion(**completion_args)
    reply_result = VistaSearchConcl.model_validate_json(resp.output_text)

    text = reply_result.reply
    return OBSERVATION_LIMIT.truncate(text, target_lang) if text else None

if __name__ == "__main__":
    async def test():
        from maica import init
        init()
        mvista_conn = await ConnUtils.mvista_conn()
        fsc = FullSocketsContainer()
        fsc.mvista_conn = mvista_conn
        print(await query_vlm(fsc, "图片上有什么", ["https://upload.edgemonix.top:28991/assets/files/2025-10-31/1761883474-832827-image-1761665233450.png", "https://upload.edgemonix.top:28991/assets/files/2025-10-31/1761883474-832827-image-1761665233450.png", "https://upload.edgemonix.top:28991/assets/files/2025-10-31/1761883474-832827-image-1761665233450.png"]))

    asyncio.run(test())
