"""
And as pre_core_pipeliner, we need a pipeline to connect everything post-generation together.

And ofc we start from MTrigger.
This could also include many things like saving session and MSpire cache.
And quality check, for sure.
"""

from typing import *

from .mtrigger_llm import MtPipeliner
from maica.mtools import ms_to_cache, quality_chk, memory_concl
from maica.maica_utils import *

_Bt = BilingualText

async def post_core_pipelines(
        session: MaicaSession,
        fsc: FullSocketsContainer,
        sp: SessionPersistent,
        st: SessionTrigger,
    ):
    """Schedule everything here."""
    session_item = session[-1]

    async def mt_pipeline():
        """
        I think this could go parallelly with other pipelines.
        """
        if (
            fsc.maica_settings.use_mt_now
        ):

            mtp = MtPipeliner(session, fsc, sp, st)
            await mtp.run_mt_pipeline()

    async def quality_chk_pipeline():
        """gen_quality_chk implementation."""
        if (
            fsc.maica_settings.extra.gen_quality_chk
            and len(session) >= 3 * 2 + 1
        ):
            res, cfd = await quality_chk(session, fsc)
            await fsc.messenger(
                'maica_quality_status',
                [res, cfd],
                200,
                no_print=True,
            )

    async def save_ms_pipeline():
        """If we have ms cache to save."""
        if (
            fsc.maica_settings.temp.mspire._mfc_m
            and fsc.maica_settings.temp.mspire._mfc_m.hash
            and not fsc.maica_settings.temp.mspire._mfc_m.result
        ):
            mfc_m = fsc.maica_settings.temp.mspire._mfc_m
            mfc_m.result = session_item.content

            await ms_to_cache(mfc_m, fsc)

    async def save_session_pipeline():
        """Saving session. Also making memory conclusion if should."""
        if (
            fsc.maica_settings.temp.chat_session > 0
        ):
            
            archiver, stat = await session.crop_length()
            if len(archiver) > 1:

                if fsc.maica_settings.extra.memory_concl_arc >= 1:
                    # Means we should conclude memory on trim
                    concl = await memory_concl(archiver, fsc)

                    if concl:
                        session[0].context.memory_concl = concl

                await archiver.to_partial_archive()

            await session.to_db()

            basic = fsc.maica_settings.basic
            limits = f"{basic.session_len_limit} tokens"
            if basic.session_rnds_limit != -1:
                limits += f" or {basic.session_rnds_limit} rounds"

            match stat:
                case 3:
                    await fsc.messenger(
                        'maica_history_sliced',
                        f"Session history was truncated after reaching the limit of {limits} and not passing quality check",
                        204,
                    )
                case 2:
                    await fsc.messenger(
                        'maica_history_sliced',
                        f"Session history was trimmed after reaching the limit of {limits}",
                        204,
                    )
                case 1:
                    await fsc.messenger(
                        'maica_history_slice_hint',
                        f"Session reached a warning threshold. History will be trimmed at {limits}",
                        200,
                        no_print=True,
                    )
                case _:
                    sync_messenger(info="Session stored, length acceptable", type=MsgType.DEBUG)

    # Finally, form all these together
    tasks_stages: list[list[Callable[[], Awaitable]]] = [
        [
            mt_pipeline,
            quality_chk_pipeline,
            save_ms_pipeline,
        ],
        [
            save_session_pipeline, # We make it wait to avoid failure behavior inconsistency
        ],
    ]

    await run_staged_tasks(tasks_stages)

    # And we should be good to move on
