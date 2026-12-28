"""Length limits shared by model output schemas and their consumers."""

from dataclasses import dataclass

from pydantic import WithJsonSchema

from .maica_utils import TargetLangType
from .talk_split import TalkSplitV2


@dataclass(frozen=True)
class OutputLimit:
    zh: int
    en: int

    def max_chars(self, target_lang: TargetLangType | None) -> int:
        return self.zh if target_lang == "zh" else self.en

    def schema(self, target_lang: TargetLangType) -> WithJsonSchema:
        # Keep validation permissive so we can trim answers from JSON-only providers.
        return WithJsonSchema({"type": "string", "maxLength": self.max_chars(target_lang)})

    def truncate(self, text: str, target_lang: TargetLangType | None, *, generated: bool = True) -> str:
        max_chars = self.max_chars(target_lang)
        # Only fresh output near maxLength may have been cut off by the decoder.
        check_end = generated and len(text) >= 0.95 * max_chars
        # Match the session's three-byte estimate for mixed text and auto mode.
        prefix = TalkSplitV2.truncate(text, max_chars, 3 * self.zh, check_end=check_end)
        if not check_end and len(prefix) == len(text):
            return text

        # Either the decoder or the local cut may have split a player placeholder.
        for marker in ("{player_name}", "[player]"):
            start = prefix.rfind(marker[0])
            if start >= 0 and len(prefix) - start < len(marker) and marker.startswith(prefix[start:]):
                return prefix[:start].rstrip()
        return prefix.rstrip()


OBSERVATION_LIMIT = OutputLimit(zh=200, en=600)
GUIDANCE_LIMIT = OutputLimit(zh=300, en=900)
MEMORY_ITEM_LIMIT = OutputLimit(zh=180, en=512)
MEMORY_CONCL_LIMIT = OutputLimit(zh=350, en=1000)
