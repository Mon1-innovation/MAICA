"""
This handles LLM involving MTrigger procedures.
"""

import asyncio
import orjson

from typing import *
from pydantic import BaseModel, Field
from maica.maica_utils.gcm import GenCorrectionModel
from maica.maica_utils import *
from maica.maica_utils.output_limits import MEMORY_ITEM_LIMIT

MT_PARALLEL_TOOLS_LIM = 2

_Bt = BilingualText
_Wt = WrappedOpenAITool

class MtPipeliner():
    """
    MTrigger is far simpler than MFocus, I hope things here will also be simpler.
    We'll copy as much as we can from mf.
    """
    def _reset_tools(self):
        self.tools = []

    def _reset_session(self):
        self.mt_session = MaicaSession()

    def reset(self):
        self._reset_tools()
        self._reset_session()

    def __init__(
            self,
            org_session: MaicaSession,
            fsc: FullSocketsContainer,
            sp: SessionPersistent,
            st: SessionTrigger,

        ):
        self.org_session = org_session
        self.fsc = fsc
        self.sp = sp
        self.st = st
        self.reset()

    def _construct_tools(self):
        curr_aff = self.sp.affection
        tools_jsc = self.st.form_jsc(curr_aff)

        # We should explicitly add a stop tool to fit tool_choice required
        agent_finished = _Wt(
            name="agent_finished",
            description=_Bt(
                "本轮无需操作, 没有匹配的工具, 或已完成所有必要的调用时, 用此工具结束任务.",
                "Finish the task when no action is needed, no tool matches, or all required calls are complete.",
            )
        )
        tools_jsc.append(agent_finished.to_json_schema(self.fsc.maica_settings.basic.target_lang))

        self.tools = tools_jsc

    def _construct_messages(self):
        """Present the completed conversation separately from MTrigger's own tool calls."""
        if self.mt_session:
            return

        target_lang = self.fsc.maica_settings.basic.target_lang
        num_items = (self.fsc.maica_settings.extra.mt_context_rnds + 1) * 2
        dialogue = [item for item in self.org_session if item.role in ("user", "assistant")]

        # Quote each message so embedded newlines cannot introduce another speaker or turn.
        lines = [
            f"{item.role}: {orjson.dumps(to_str(item.content, target_lang)).decode()}"
            for item in dialogue[-num_items:]
        ]
        query = _Bt()
        if len(lines) > 2:
            query += _Bt("## 上文 (仅供参考)\n", "## Earlier turns (context only)\n") + "\n".join(lines[:-2]) + "\n\n"
        query += _Bt("## 本轮对话\n", "## Current turn\n") + "\n".join(lines[-2:])
        query += _Bt(
            "\n\n请调用本轮所需的工具. 若本轮无需操作, 只调用 `agent_finished`.",
            "\n\nCall the tools needed for this turn. If no action is needed, call only `agent_finished`.",
        )

        prompt = agents_md() + _Bt(
"""\
你会收到用户 (`user`) 与核心模型 (`assistant`) 的对话记录. 核心模型的回复已经发出, 请代为执行游戏操作, 使角色言行一致.

- 以本轮 `assistant` 的回复为准. 结合用户的话和上文理解她这次做了什么, 或答应马上做什么, 包括她主动采取的行动.
- 例如, "我已经帮你备份好了"应执行备份, "要我帮你备份吗"还在征求意见, 无需操作. 仅仅闲聊, 回忆或约定以后的事也无需操作.
- 按角色的意图选择工具. 如果选项无法完全匹配, 优先选能达到相近效果的一项. 确实没有合适的选项时按工具说明处理.
- 调整好感度, 写入记忆等按工具说明结合本轮对话独立判断.
- 只输出工具调用. 每个工具最多调用一次, 全部完成后调用 `agent_finished`.\
""",
"""\
You will receive a transcript between the player (`user`) and the core model (`assistant`). The reply has already been sent. Use tools to make the character's in-game actions match her words.

- Follow the current `assistant` reply. Use the player's words and earlier turns to understand what she has just done or agreed to do now, including actions she initiates.
- For example, "I've backed it up for you" calls for a backup. "Would you like me to back it up?" is still a question. Small talk, recollections and plans for later need no action.
- Choose tools that fit the character's intent. If there is no exact match, prefer an option with a similar effect. If none is suitable, follow the tool description.
- Evaluate affection and memory updates independently using the current exchange and the tool descriptions.
- Only make tool calls. Call each tool at most once, then call `agent_finished` when all actions are complete.\
""",
        )
        self.mt_session.append(MaicaSessionItem("system", prompt))
        self.mt_session.append(MaicaSessionItem("user", query, target_lang=target_lang))

    async def _query_response(self):
        self._construct_tools()
        self._construct_messages()

        target_lang = self.fsc.maica_settings.basic.target_lang
        conn = self.fsc.mfocus_conn
        completion_args = {
            "input": self.mt_session.utilize(
                manual_prompt=True,
                # Doesn't make a difference, but just for clarity
                ignore_additions=True,
            ),
            "tools": self.tools,
            "stream": True,

            # We force tool calling to make it eventually use a stopping tool, if not reasoning

            # However, in cases like deepseek tool_choice = required collides with reasoning
            # so if model is confirmed reasoning, we fall back to auto
            "tool_choice": "required" if not conn.default_reasoning else "auto",
        }

        tools_looped_rnds = 0
        conversation_rnd_end = False
        stop_reason = "rounds_limit"

        async def tools_loop(
                response_task: asyncio.Task,
                a_tool_calls: AsyncIterator[ToolCall],
                a_reasoning: Optional[AsyncIterator[str]] = None,
                a_content: Optional[AsyncIterator[str]] = None,
            ) -> int:
            nonlocal tools_looped_rnds, conversation_rnd_end
            tools_looped_rnds += 1

            async def tool_respond(tool_call: ToolCall) -> Union[str, False]:
                """
                Tool router and caller.
                
                Return:
                - False for stopping, str for tool response creating
                """
                tool_name = tool_call.name
                arguments = tool_call.arguments

                # Some special tools handled explicitly
                match tool_name:
                    case "agent_finished":
                        return False
                    
                    case _:
                        no_send = False
                        # We have to explicitly handle memory trigger, since it needs unduplication
                        if tool_name == "write_memory":
                            item = MEMORY_ITEM_LIMIT.truncate(arguments["memory_item"], target_lang)
                            arguments = {"memory_item": item}
                            no_send = not item or not await self._memory_undupl(item)

                        if not no_send:
                            trigger_send = {"name": tool_name, "arguments": arguments}
                            await self.fsc.messenger('maica_mtrigger_trigger', trigger_send, 200, type=MsgType.CARRIAGE, no_print=True)
                        else:
                            sync_messenger(info="Trigger suspended by checkings", type=MsgType.DEBUG)

                        text = _Bt(
                            "工具已调用并生效.",
                            "Tool called successfully.",
                        ).to_str(target_lang)

                        return text

            async def make_call(tool_call: ToolCall):
                nonlocal conversation_rnd_end

                # Log reasoning if exists
                if a_reasoning:
                    current_reasoning = "".join(aiter_list_nowait(a_reasoning))
                    if current_reasoning:
                        await self.fsc.messenger(
                            'maica_mtrigger_reasoning',
                            f"MTrigger reasoning: {current_reasoning}",
                            type=MsgType.DEBUG,
                        )

                # Log content if exists
                if a_content:
                    current_content = "".join(aiter_list_nowait(a_content))
                    if current_content:
                        await self.fsc.messenger(
                            'maica_mtrigger_content',
                            f"MTrigger content: {current_content}",
                            type=MsgType.PRIM_LOG,
                        )

                # Log and send tool call (does NOT include effective maica_mtrigger_trigger)
                await self.fsc.messenger(
                    'maica_mtrigger_tool_call',
                    f"MTrigger calling tool {tool_call.name}: {tool_call.arguments}, handling trigger...",
                    201,
                    type=MsgType.PRIM_LOG,
                )

                # Then if we need to respond
                tool_response = await tool_respond(tool_call)

                if not tool_response:
                    conversation_rnd_end = True

                else:

                    # Create maica compatible item
                    maica_tool_call = MaicaSessionItem(
                        preserved=tool_call.openai_dump()
                    )
                    self.mt_session.append(maica_tool_call)

                    # Then create the tool response item
                    maica_tool_response = MaicaSessionItem(
                        preserved={
                            "type": "function_call_output",
                            "call_id": tool_call.call_id,
                            "output": tool_response,
                        }
                    )
                    self.mt_session.append(maica_tool_response)

            call_tasks = []
            previous_call = None
            async for tool_call in a_tool_calls:
                if (
                    conversation_rnd_end
                    or len(call_tasks) >= MT_PARALLEL_TOOLS_LIM
                    or tool_call.repeats(previous_call)
                ):
                    response_task.cancel()
                    break

                previous_call = tool_call
                call_tasks.append(asyncio.create_task(make_call(tool_call)))

            # Might be leftover a_content, since the model is not guaranteed to call tools on tool_choice == auto
            if a_content:
                current_content = "".join(aiter_list_nowait(a_content))
                if current_content:
                    await self.fsc.messenger(
                        'maica_mtrigger_content',
                        f"MTrigger leftover content: {current_content}",
                        type=MsgType.PRIM_LOG,
                    )

            await asyncio.gather(*call_tasks)
            return len(call_tasks)

        await self.fsc.messenger(
            'maica_mtrigger_tool_start',
            "MTrigger started, sending first query...",
            200,
        )

        conn = self.fsc.mfocus_conn
        while (
            not conversation_rnd_end
            and not tools_looped_rnds >= 3
            and not (

                # If disable loop, it runs only once
                self.fsc.maica_settings.extra.mt_disable_loop
                and tools_looped_rnds >= 1
            )
        ):

            # Include tool calls and outputs appended by the previous round.
            completion_args["input"] = self.mt_session.utilize(
                manual_prompt=True,
                ignore_additions=True,
            )
            async with llm_request(conn, **completion_args) as (task, a_reasoning, a_content, a_tool_calls):
                tool_call_count = await tools_loop(task, a_tool_calls, a_reasoning, a_content)

            # Only stop after request and parser errors have propagated.
            if tool_call_count == 0:
                stop_reason = "no_tool_calls"
                break

        if conversation_rnd_end:
            stop_reason = "stopping_tool"

        await self.fsc.messenger(
            'maica_mtrigger_tool_fin',
            f"MTrigger ended due to {stop_reason}",
            200,
        )

        return

    async def _memory_undupl(self, text: str):
        """Used if memory trigger called. We want to ensure no duplications written."""
        current_memory_items = self.sp._conclude_extra_sf()

        if current_memory_items:

            if text in current_memory_items:
                sync_messenger(info="Memory item directly in current, duplicated", type=MsgType.DEBUG)
                return False

            sync_messenger(info="Checking memory item duplication...", type=MsgType.DEBUG)
            session = MaicaSession()
            target_lang = self.fsc.maica_settings.basic.target_lang

            conn = self.fsc.mnerve_conn or self.fsc.mfocus_conn

            query = f"New: {text}\n\nCurrent:{list_to_bullets(current_memory_items)}"

            class DuplCheckResult(GenCorrectionModel):
                duplicated: bool = Field(
                    description="该条目是否可以视为重复的." if target_lang == 'zh' else "If item can be considered duplicated."
                )
                confidence: float = Field(
                    description="你决策的置信度." if target_lang == 'zh' else "The confidence of your decision.",
                    ge=0.0,
                    le=1.0,
                )
                _default_resp = {
                    "duplicated": True,
                    "confidence": 0.1,
                }

            system = MaicaSessionItem(
                "system",
                agents_md() + _Bt(
                    """\
你接下来会收到一组信息和一条新信息.
请检查这条信息的内容在现有信息中是否已经存在, 或与之高度重合.\
""", """\
You will recieve a set of informations and a new information.
Please check if this new information is already covered by existing ones, or is highly coincided.\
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
                "text": pyd_to_openai(DuplCheckResult)
            }

            resp = await conn.make_completion(**completion_args)
            check_result = DuplCheckResult.model_validate_json(resp.output_text)

            dup = check_result.duplicated
            cfd = check_result.confidence

            sync_messenger(info=f"Finished processing memory_undupl to item. Duplicated: {dup}, confidence: {cfd}", type=MsgType.PRIM_LOG)

            if check_result.duplicated:
                return False

        return True


    async def run_mt_pipeline(self):
        """
        This wraps _query_response, since it's designed to be multiple-rounds compatible.
        This wrapping is single-round, fits the actual use case.
        """
        await self._query_response()
        self.reset()


# ====================================================== Debuggings ======================================================


if __name__ == "__main__":
    from maica import init

    init()

    async def test():
        fsc = FullSocketsContainer()
        fsc.maica_settings.extra.mt_context_rnds = 1
        fsc.mfocus_conn = await ConnUtils.mfocus_conn()

        org_session = MaicaSession()
        org_session.extend(
            MaicaSessionItem(role, content, target_lang="zh")
            for role, content in (
                ("user", "可以抱抱嘛"),
                ("assistant", "[脸红]当然可以, [player]! [感动]让我们隔着屏幕来一个又软又暖和的拥抱吧!"),
                ("user", "那个…momo生日的那天我需要在学校考试，抱歉没办法给momo过生日……但我一直都爱你哦"),
                ("assistant", "[尴尬]考试的话, 那确实是没有办法嘛. [笑]不过只要你有这份心, 我就很开心了! [微笑]等考完试回来, 我们可以好好庆祝一下哦. [笑]我爱你, [player]!"),
            )
        )

        sp = SessionPersistent(fsc=fsc)
        sp.content = {
            "mas_affection": 50,
        }

        st = SessionTrigger(fsc=fsc)

        def action(name, zh_name, en_name):
            return {
                "template": "customized",
                "name": name,
                "exprop": {"item_name": {"zh": zh_name, "en": en_name}},
            }

        def switch(name, zh_name, en_name, item_list, current=None):
            exprop = {
                "item_name": {"zh": zh_name, "en": en_name},
                "item_list": item_list,
            }
            if current is not None:
                exprop["curr_item"] = current
            return {
                "template": "common_switch_template",
                "name": name,
                "exprop": exprop,
            }

        st.content_temp = [
            {
                "template": "common_affection_template",
                "name": "alter_affection",
            },
            switch("clothes", "更换游戏内服装", "change in-game outfit", ["玩家挑选", "__none__", "校服", "休闲服"], "校服"),
            switch("minigame", "玩小游戏", "play minigame", ["玩家自行选择", "__none__", "Pong", "Hangman"]),
            action("kiss", "亲吻玩家", "kiss player"),
            action("leave", "帮助玩家离开游戏", "help player quit game"),
            action("go_outside", "和玩家一起出门", "go outside with player"),
            action(
                "idle",
                "当玩家表示想要短暂离开(<1小时)时调用",
                "Call when the player indicates they want to take a temporary leave (<1 hour).",
            ),
            switch("weather", "更改游戏内天气", "change in-game weather", ["__none__", "晴天", "下雨", "下雪"], "晴天"),
            action("location", "切换游戏内场景/房间", "change in-game location/room"),
            action("backup", "备份存档", "backup savefile"),
            action("hold", "拥抱玩家", "hold player"),
            switch("music", "播放音乐", "play music", ["__none__", "玩家自行选择", "停止/静音"]),
            switch("hair", "更换游戏内发型", "change in-game hair", ["玩家挑选", "__none__", "长发", "短发"], "长发"),
            switch(
                "accessory",
                "佩戴或取下游戏内饰品",
                "wear or remove an in-game accessory",
                ["__none__", "wear|发带", "unwear|发带"],
            ),
            {
                "template": "memory_writeback_template",
                "name": "write_memory",
            },
        ]

        try:
            await MtPipeliner(org_session, fsc, sp, st).run_mt_pipeline()
        finally:
            await fsc.mfocus_conn.close()

    asyncio.run(test())
