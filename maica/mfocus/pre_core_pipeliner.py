"""
Just as we said, we need a pipeline to connect everything pre-generation together.

Could include:
- MFocus main of course
- mf_check_mt
...
"""
from typing import *

from .mfocus_llm import MfPipeliner, ToolsResults
from .agent_modules import AgentTools, agent_tools
from maica.mtools import make_postmail, make_inspire, ms_from_cache, zsco
from maica.maica_utils import *

_Bt = BilingualText

async def pre_core_pipelines(
        session: MaicaSession,
        fsc: FullSocketsContainer,
        sp: SessionPersistent,
        st: SessionTrigger,
    ):
    """Schedule everything here."""
    session_item = session[-1]

    # Tools result must be kept along the whole procedure to ensure filtering working
    tools_results: ToolsResults = {}


    async def name_repl_pipeline():
        """Simple pipeline to assign real name if required."""
        # prompt_pname_repl implementation
        if fsc.maica_settings.pname_repl_now:
            pname = sp.pname
            if pname:
                sync_messenger(info=f"Using pname {pname} due to prompt_pname_repl", type=MsgType.DEBUG)
                session_item.context.player_name = pname
        # prompt_monika_nickname implementation
        if fsc.maica_settings.monika_nickname_now:
            mname = sp.mname
            if mname:
                sync_messenger(info=f"Adding mname {mname} due to prompt_monika_nickname", type=MsgType.DEBUG)
                session_item.context.monika_nickname = mname


    async def mf_pipeline():
        """
        This shall go last in sequence, since any extra known_info is useful.
        The ultimate goal of MFocus is just filling known_info.
        """
        if (
            fsc.maica_settings.use_mf_now
        ):

            mfp = MfPipeliner(session, fsc, sp, tools_results)
            generated_guidance, parsed_results = await mfp.run_mf_pipeline()

            # We pop all tool results to apply the parsed results
            for i in agent_tools:
                session_item.context.known_info.pop(i, None)

            # Then we inject what we got into session
            if (
                fsc.maica_settings.mf_concl_now
                and generated_guidance
            ):
                session_item.context.known_info.update({"generated_guidance": generated_guidance})
            else:
                session_item.context.known_info.update(parsed_results)


    async def precheck_mt_pipeline():
        """Former react_trigger. Pre-detects if request could be satisfied by mt."""
        if (
            # This does not actually require mf, suprisingly
            # But still we need to confirm prompt writable
            fsc.maica_settings.prompt_writable
            and fsc.maica_settings.use_mt_now
            and fsc.maica_settings.extra.mf_precheck_mt
        ):
            requested, operation = await st.predict_trigger(session_item.content)
            sync_messenger(info=f"Precheck mt responded, requested: {requested}, operation: {operation}", type=MsgType.PRIM_LOG)

            if requested:
                if operation:
                    label = st.operation_label(operation)
                    t = _Bt(
                        "你可以完成{player_name}的请求(",
                        "You can satisfy {player_name}'s request(",
                    ) + label + _Bt(
                        "), 请作正面回答.",
                        "), please answer positively.",
                    )
                else:
                    t = _Bt(
                        "{player_name}的请求可能无法完成, 请根据实际情况作答.",
                        "{player_name}'s request could be not satisfiable, please answer according to actual situation.",
                    )
                session_item.context.known_info.update({"mt_prediction": t})


    async def form_mp_pipeline():
        """
        This shall go first in sequence, since it fills content.
        We have a tiny clever design to let mn detect if mp is poem or letter. Now we do it here together with letter forming.
        """
        if (
            fsc.maica_settings.temp.activated == "mpostal"
        ):
            prompt_text = await make_postmail(fsc)
            session_item.content = prompt_text


    async def form_ms_pipeline():
        """Basically same position with mp_pipeline."""
        if (
            fsc.maica_settings.temp.activated == "mspire"
        ):
            prompt_text = await make_inspire(fsc)
            prompt_text = replace_prompt_placeholders(
                prompt_text.to_str(fsc.maica_settings.basic.target_lang),
                {"player_name": session_item.context.player_name},
            )
            session_item.content = prompt_text

            # MSpire has cache mechs
            if (
                fsc.maica_settings.temp.mspire.use_cache
                # We disable cache in multi-rounds
                and not len(session) > 2
            ):
                mfc_m = await ms_from_cache(prompt_text, fsc)
                fsc.maica_settings.temp.mspire._mfc_m = mfc_m


    async def const_mf_pipeline():
        """Call tools for mf_const_tools and mf_const_sf_access."""
        if (
            # (Kind of) suprisingly it does not actually require mf to be enabled
            # Still, we need to confirm prompt writable
            fsc.maica_settings.prompt_writable
        ):

            mf_const_tools = fsc.maica_settings.extra.mf_const_tools
            mf_const_sf_access = fsc.maica_settings.extra.mf_const_sf_access

            toolbox = AgentTools(fsc, sp)

            # Tweak mf_const_tools level if twk_info should be applied
            # The datetime and possibly weather will be useful for MP and MS, especially when they don't actively call tools by default
            if fsc.maica_settings.temp.common.twk_info:
                mf_const_tools = max(mf_const_tools, 2)

            if mf_const_tools >= 1:

                sync_messenger(info="MFocus calling mf_const_tools level 1", type=MsgType.DEBUG)
                for tool_name in ("time_acquire", "event_acquire"):
                    # By this const param, we mark this tool query is sent by mf_const_tools which may affect tools' behavior
                    # All mf tools are enforced to accept **kwrags, so this is fine even when it does nothing
                    tools_results[tool_name] = await getattr(toolbox, tool_name)(const=True)

            if mf_const_tools >= 2:

                sync_messenger(info="MFocus calling mf_const_tools level 2", type=MsgType.DEBUG)
                for tool_name in ("date_acquire", "weather_acquire"):
                    tools_results[tool_name] = await getattr(toolbox, tool_name)(const=True)

            if (
                mf_const_sf_access >= 1
                and fsc.real_sf_access_impl >= 1
            ):
                sync_messenger(info="MFocus calling mf_const_sf_access", type=MsgType.DEBUG)
                tool_name = "persistent_acquire"
                text, body = await getattr(toolbox, tool_name)(query=session_item.content, const=True)
                
                sync_messenger(info=f"MFocus mf_const_sf_access responded: {text}", type=MsgType.INFO)
                tools_results[tool_name] = (text, body)

            # Why we keep empty here:
            # In short terms, to prevent MFocus calling known-already info again, even if the answer is "there's no".
            # At the end of mf_pipeline, another parse_tools_results is run but ignore_empty = True.
            # This way only MFocus model gains a full glance of negative info, core model's prompt still keeps concise.
            parsed_results = MfPipeliner.parse_tools_results(tools_results, ignore_empty=False)
            session_item.context.known_info.update(parsed_results)


    async def std_content_pipeline():
        """A simple pipeline to make session_item.content str, to avoid confusion."""
        session_item.content = to_str(session_item.content, fsc.maica_settings.basic.target_lang)


    async def generic_helper_pipeline():
        """Utilizes RAG to search datasets for zero-shot like learning for generic core model."""
        if (
            fsc.maica_settings.prompt_system_writable
            and zsco.generic_helper
        ):
            res_set = await zsco.generic_helper.search(session_item.content)
            session_item.context.generic_help = list(res_set)


    # Finally, form all these together
    tasks_stages: list[list[Callable[[], Awaitable]]] = [
        [
            name_repl_pipeline, # sync
        ],
        [
            form_mp_pipeline,
            form_ms_pipeline,
        ],
        [
            std_content_pipeline, # sync
        ],
        [
            const_mf_pipeline,

            # begin here
            generic_helper_pipeline,
            precheck_mt_pipeline, 
        ],
        [
            mf_pipeline,

            # retrieve here
            generic_helper_pipeline,
            precheck_mt_pipeline,
        ],
    ]

    await run_staged_tasks(tasks_stages)

    # And we should be good to move on
