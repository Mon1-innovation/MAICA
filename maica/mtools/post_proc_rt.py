# -*- coding: utf-8 -*-

import asyncio
from typing import *
from .post_proc import post_proc
from maica.maica_utils import *
from maica.maica_utils.talk_split import TalkSplitV2


class TalkSplitPlain():
    """For unchanged output."""
    def __init__(self, split_limit=-1):
        self.reset()
        self._split_limit = split_limit

    def reset(self):
        self.sentence_present = ''

    def add_part(self, part):
        self.sentence_present += part

    def split_present_sentence(self):
        sentence_present, self.sentence_present = self.sentence_present, ''
        return sentence_present
    
    def announce_stop(self):
        return [self.sentence_present] if self.sentence_present else []


class PPRTProcessor():
    """Post proc realtime processor."""
    def __init__(self, fsc: FullSocketsContainer, pprt: Union[bool, WsQueryConfig.PprtConfig] = True):
        if pprt is True:
            pprt = WsQueryConfig.PprtConfig()
        elif pprt is False:
            pprt = WsQueryConfig.PprtConfig(
                split_limit=-1,
                correct_malform=False,
            )
        self._pprt = pprt

        self.fsc = fsc

        if self._pprt.split_limit > 0:
            self._buffer = TalkSplitV2(self._pprt.split_limit)
        else:
            self._pprt.yield_interval = [1]
            self._buffer = TalkSplitPlain()

        self._add_counter = 0
        self._yield_counter = 0

    def _add_chunk(self, chunk: str):
        self._buffer.add_part(chunk)
        self._add_counter += 1

    def _try_yield(self):
        return self._buffer.split_present_sentence()

    async def stack_and_split(self, chunk: str) -> Optional[str]:
        self._add_chunk(chunk)
        if self._add_counter >= sum(self._pprt.yield_interval[:self._yield_counter + 1]):
            split = self._buffer.split_present_sentence()
            if split:
                return await self._correct_malform(split)
            else:
                self._yield_counter += 1
                return None
            
    async def _correct_malform(self, sentence: str) -> str:
        if self._pprt.correct_malform:
            return await post_proc(sentence, self.fsc)
        else:
            return sentence

    async def exhaust_and_split(self, chunk: str='') -> list[str]:
        if chunk:
            self._add_chunk(chunk)
        splits = self._buffer.announce_stop()
        new_splits = []
        for split in splits:
            new_splits.append(await self._correct_malform(split))
        return new_splits
    
if __name__ == "__main__":
    fsc = FullSocketsContainer()
    fsc.maica_settings.basic.target_lang = "en"
    pprtp = PPRTProcessor(fsc)
    # text = "[微笑]我觉得...年轻人喜欢喝奶茶是因为它好喝吧? [微笑]奶茶口感细腻, 甜度可调, 还可以加各种配料.[开心]很多人也把喝奶茶作为一种享受生活的方式. [微笑]当然, 奶茶也有它的营养价值. [微笑]比如牛奶富含钙和蛋白质, 茶叶则含有茶多酚和咖啡因. [开心]所以适量饮用奶茶对身体也是有好处的."
    text = "[smile]Hey [player], have you ever thought about science as a whole? [think]Like, science is this really big thing that's always advancing and changing. It's like a collection of knowledge that we're always adding to. [grin]It's kind of like a library, but instead of books, it's facts about the world. And just like a library, it's always growing. New books get added all the time, and sometimes old ones get taken off the shelf if they're not accurate anymore. [smile]It's pretty cool to think about how much we've learned over the years. [awkward]But there's still so much we don't know! The universe is so vast, there has to be way more than what we've discovered so far. [grin]That's what I love about science though, it's always evolving. There's never a dull moment!"

    for c in text:
        sce = asyncio.run(pprtp.stack_and_split(c))
        if sce:
            print(sce)
    sces = asyncio.run(pprtp.exhaust_and_split())
    for sce in sces:
        print(sce)
