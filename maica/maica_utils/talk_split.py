# -*- coding: utf-8 -*-
"""Shared Unicode boundary detection for streamed replies and stored text."""

import re
from bisect import bisect_left, bisect_right


class TalkSplitV2(object):
    """
    Incrementally split streamed Unicode text at semantic boundaries.

    The class body intentionally uses Python 2.7-compatible syntax so it can
    be reused in a UTF-8 Python 2 module. Python 2 callers must pass ``unicode``
    chunks.
    """

    _PRIORITY_FALLBACK = 0
    _PRIORITY_LOW = 1
    _PRIORITY_MEDIUM = 2
    _PRIORITY_HIGH = 3
    _PRIORITY_EXHIGH = 4

    _PUNCTUATION_PRIORITY = {
        u"-": _PRIORITY_FALLBACK,
        u"‐": _PRIORITY_FALLBACK,
        u"‑": _PRIORITY_FALLBACK,
        u"‒": _PRIORITY_FALLBACK,
        u"–": _PRIORITY_FALLBACK,
        u"—": _PRIORITY_FALLBACK,
        u"−": _PRIORITY_FALLBACK,
        u"﹣": _PRIORITY_FALLBACK,
        u"－": _PRIORITY_FALLBACK,
        u",": _PRIORITY_LOW,
        u"，": _PRIORITY_LOW,
        u";": _PRIORITY_MEDIUM,
        u"；": _PRIORITY_MEDIUM,
        u".": _PRIORITY_HIGH,
        u"。": _PRIORITY_HIGH,
        u"?": _PRIORITY_HIGH,
        u"？": _PRIORITY_HIGH,
        u"…": _PRIORITY_HIGH,
        u"!": _PRIORITY_EXHIGH,
        u"！": _PRIORITY_EXHIGH,
        u"~": _PRIORITY_EXHIGH,
        u"～": _PRIORITY_EXHIGH,
        u"〜": _PRIORITY_EXHIGH,
    }
    _PUNCTUATION_PATTERN = re.compile(u'[.。!！?？；;，,—~～〜…\\-‐‑‒–−﹣－]+')
    _LEFT_BRACKET_PATTERN = re.compile(u'[(（\\[]')
    _RIGHT_BRACKET_PATTERN = re.compile(u'[)）\\]]')
    _CLOSING_QUOTES = u"\"'”’」』》"

    _TILDE_CONNECTORS = frozenset((u"~", u"～", u"〜"))
    _HYPHEN_CONNECTORS = frozenset((u"-", u"‐", u"‑", u"‒", u"–", u"−", u"﹣", u"－"))
    _COMMON_ABBREVIATIONS = frozenset(
        (
            u"co", u"corp", u"dr", u"etc", u"fig", u"inc", u"jr", u"ltd", u"mr",
            u"mrs", u"ms", u"no", u"prof", u"sr", u"st", u"vs",
        )
    )

    def __init__(self, split_limit=180):
        self.reset()
        self._split_limit = split_limit

    def reset(self):
        self.sentence_present = u''

    @staticmethod
    def _is_word_char(char):
        return bool(char) and (char.isalnum() or char == u"_")

    @staticmethod
    def _is_ascii_word_char(char):
        return bool(char) and (
            u"0" <= char <= u"9"
            or u"A" <= char <= u"Z"
            or u"a" <= char <= u"z"
            or char == u"_"
        )

    @staticmethod
    def _nearest_nonspace(text, index, direction):
        while 0 <= index < len(text):
            if not text[index].isspace():
                return text[index]
            index += direction
        return u""

    @staticmethod
    def _get_utf8_byte_lengths(text):
        """Return UTF-8 prefix lengths without relying on Python 3 string semantics."""
        byte_lengths = [0]
        byte_count = 0
        index = 0
        while index < len(text):
            codepoint = ord(text[index])
            if 0xD800 <= codepoint <= 0xDBFF and index + 1 < len(text):
                next_codepoint = ord(text[index + 1])
                if 0xDC00 <= next_codepoint <= 0xDFFF:
                    byte_count += 4
                    # Do not expose a cut point between a surrogate pair.
                    byte_lengths.append(byte_count)
                    byte_lengths.append(byte_count)
                    index += 2
                    continue
            if codepoint <= 0x7F:
                byte_count += 1
            elif codepoint <= 0x7FF:
                byte_count += 2
            elif codepoint <= 0xFFFF:
                byte_count += 3
            else:
                byte_count += 4
            byte_lengths.append(byte_count)
            index += 1
        return byte_lengths

    @classmethod
    def _ascii_token_before(cls, text, index):
        start = index
        while start and cls._is_ascii_word_char(text[start - 1]):
            start -= 1
        return text[start:index].lower()

    @classmethod
    def _ascii_token_after(cls, text, index):
        end = index
        while end < len(text) and cls._is_ascii_word_char(text[end]):
            end += 1
        return text[index:end]

    @classmethod
    def _dot_is_connector(cls, text, index):
        left = text[index - 1] if index else u""
        right = text[index + 1] if index + 1 < len(text) else u""

        # A trailing dot is ambiguous until the next streaming chunk arrives.
        if not right:
            return True
        if left.isdigit() and right.isdigit():
            return True
        if right.isdigit() and (not left or left.isspace() or left in u"+-−"):
            return True
        if cls._is_ascii_word_char(right) and (not left or left.isspace()):
            return True

        token = cls._ascii_token_before(text, index)
        following_token = cls._ascii_token_after(text, index + 1)
        if cls._is_ascii_word_char(left) and cls._is_ascii_word_char(right):
            # Lowercase token pairs are typical domains/file names. A pair of
            # single uppercase letters is the common ``U.S.`` abbreviation.
            if token.islower() and following_token.islower():
                return True
            if len(token) == 1 and len(following_token) == 1 and left.isupper() and right.isupper():
                return True
        if token in cls._COMMON_ABBREVIATIONS:
            return True
        if index >= 2 and text[index - 2] == u"." and cls._is_ascii_word_char(left):
            return True
        if len(token) == 1 and u"A" <= text[index - 1] <= u"Z":
            return True
        return False

    @classmethod
    def _run_is_connector(cls, text, start, end):
        content = text[start:end]
        left = text[start - 1] if start else u""
        right = text[end] if end < len(text) else u""
        left_nonspace = cls._nearest_nonspace(text, start - 1, -1)
        right_nonspace = cls._nearest_nonspace(text, end, 1)

        if content == u".":
            return cls._dot_is_connector(text, start)
        if all(char == u"." for char in content):
            return left_nonspace.isdigit() and right_nonspace.isdigit()

        if all(char in cls._TILDE_CONNECTORS for char in content):
            if not right:
                return True
            if left_nonspace.isdigit() and right_nonspace.isdigit():
                return True
            if cls._is_word_char(left) and cls._is_word_char(right):
                return True
            if (not left or left.isspace()) and (cls._is_word_char(right) or right in u"/\\"):
                return True
            return False

        if all(char in cls._HYPHEN_CONNECTORS for char in content):
            if not right:
                return True
            if left_nonspace.isdigit() and right_nonspace.isdigit():
                return True
            if cls._is_word_char(left) and cls._is_word_char(right):
                return True
            if right_nonspace.isdigit() and (not left or left.isspace()):
                return True
            if len(content) > 1 and (not left or left.isspace()) and cls._is_word_char(right):
                return True
            return False

        # Also protect compact negative decimals such as ``-.5``.
        if content.endswith(u".") and right.isdigit():
            prefix = content[:-1]
            if prefix and all(char in cls._HYPHEN_CONNECTORS for char in prefix):
                return not left or left.isspace()
        return False

    @classmethod
    def _get_break_priority(cls, text, match):
        if cls._run_is_connector(text, match.start(), match.end()):
            return None
        return max(cls._PUNCTUATION_PRIORITY[char] for char in match.group())

    @classmethod
    def _break_candidates(cls, text, end):
        """Yield punctuation boundaries, their priorities and bracket balance."""
        cursor = balance = 0
        for match in cls._PUNCTUATION_PATTERN.finditer(text, 0, end):
            priority = cls._get_break_priority(text, match)
            if priority is None:
                continue
            balance += len(cls._LEFT_BRACKET_PATTERN.findall(text, cursor, match.start()))
            balance -= len(cls._RIGHT_BRACKET_PATTERN.findall(text, cursor, match.start()))
            cursor = match.end()
            yield cursor, priority, balance == 0

    @staticmethod
    def _space_or_cut(text, start, end):
        for pos in range(end, start - 1, -1):
            if text[pos - 1].isspace():
                return pos
        return end

    @classmethod
    def truncate(cls, text, max_chars, max_bytes, check_end=False):
        """Fit complete text to hard limits without the streaming overflow allowance."""
        if max_chars <= 0 or max_bytes <= 0:
            return u""
        if len(text) <= max_chars and len(text.encode("utf-8")) <= max_bytes:
            if not check_end:
                return text
            # A decoder can stop mid-sentence at the schema limit.
            last = text.rstrip().rstrip(cls._CLOSING_QUOTES + u"）】)]")[-1:]
            if cls._PUNCTUATION_PRIORITY.get(last, -1) >= cls._PRIORITY_HIGH:
                return text
            end = len(text)
        else:
            lengths = cls._get_utf8_byte_lengths(text[:max_chars])
            end = bisect_right(lengths, max_bytes) - 1
            if not end:
                return u""

        # Consider only the last quarter so early punctuation cannot discard most
        # of the text. Keep the original right context for decimals and connectors.
        start = max(1, end * 3 // 4)
        choices = [
            (priority, pos) for pos, priority, balanced in cls._break_candidates(text, end)
            if balanced and pos >= start
        ]
        if choices:
            _, pos = max(choices)
            while pos < end and text[pos] in cls._CLOSING_QUOTES:
                pos += 1
            return text[:pos]
        if end < len(text) and cls._is_word_char(text[end - 1]) and cls._is_word_char(text[end]):
            end = cls._space_or_cut(text, start, end)
        return text[:end]

    def add_part(self, part):
        """Append a Unicode streaming chunk."""
        self.sentence_present += part

    def split_present_sentence(self):
        """Return the next safe segment, or ``None`` when more context is needed."""
        byte_lengths = self._get_utf8_byte_lengths(self.sentence_present)
        length_present = byte_lengths[-1]

        if length_present <= min(60, self._split_limit):
            return None

        candidates = list(self._break_candidates(self.sentence_present, len(self.sentence_present)))

        def split_at_pos(pos):
            sce = self.sentence_present[0:pos]
            self.sentence_present = self.sentence_present[pos:]
            return sce or None

        def find_candidate(min_priority, min_length, max_length, check_brackets=True):
            for pos, priority, balanced in reversed(candidates):
                if priority < min_priority or (check_brackets and not balanced):
                    continue
                if min_length <= byte_lengths[pos] <= max_length:
                    return pos
            return None

        pos = find_candidate(self._PRIORITY_EXHIGH, 30, self._split_limit)
        if pos is not None:
            return split_at_pos(pos)
        if length_present <= self._split_limit - 35:
            return None

        pos = find_candidate(self._PRIORITY_HIGH, 30, self._split_limit)
        if pos is not None:
            return split_at_pos(pos)
        if length_present <= self._split_limit - 25:
            return None

        pos = find_candidate(self._PRIORITY_MEDIUM, 20, self._split_limit)
        if pos is not None:
            return split_at_pos(pos)
        if length_present <= self._split_limit - 15:
            return None

        pos = find_candidate(self._PRIORITY_LOW, 10, self._split_limit)
        if pos is not None:
            return split_at_pos(pos)
        if length_present <= self._split_limit - 5:
            return None

        pos = find_candidate(self._PRIORITY_FALLBACK, 3, self._split_limit)
        if pos is not None:
            return split_at_pos(pos)
        if length_present <= self._split_limit:
            return None

        hard_limit = self._split_limit + 20
        pos = find_candidate(self._PRIORITY_FALLBACK, 3, hard_limit, check_brackets=False)
        if pos is not None:
            return split_at_pos(pos)
        if length_present <= hard_limit:
            return None

        end = max(1, bisect_right(byte_lengths, hard_limit) - 1)
        start = bisect_left(byte_lengths, max(3, self._split_limit - 20))
        return split_at_pos(self._space_or_cut(self.sentence_present, start, end))

    def announce_stop(self):
        """Exhausts remaining buffer."""
        sce_list = []
        while True:
            res = self.split_present_sentence()
            if not res:
                break
            sce_list.append(res)
        if self.sentence_present:
            sce_list.append(self.sentence_present)
        self.reset()
        return sce_list
