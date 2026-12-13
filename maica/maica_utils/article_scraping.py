"""Select short, readable excerpts from Wikipedia's plain-text extracts."""

import re
from collections import deque
from collections.abc import Iterator
from itertools import chain, islice

from wikipediaapi import WikipediaPageSection
from zhconv import convert


_SKIP_SECTIONS = {
    "参考", "参考资料", "参考文献", "参考来源", "资料来源", "引用", "来源",
    "注释", "注解", "备注", "脚注", "注脚", "参见", "另见", "相关条目",
    "外部链接", "外部连结", "延伸阅读", "扩展阅读", "书目",
    "references", "notes", "footnotes", "citations", "sources", "bibliography",
    "notes and references", "references and notes", "works cited", "see also",
    "external links", "further reading",
}
_SENTENCE_END = re.compile(r"""[。！？]+[」』”’）》]*|[.!?]+["'”’)]*(?=\s|$)""")
_ABBREVIATION = re.compile(r"\b(?:[A-Z]|Mr|Mrs|Ms|Dr|Prof|St|vs|e\.g|i\.e)\.$")
_BULLET = re.compile(r"^(?:[*#•▪]+\s*|[-–—]\s+|\d+[.)、]\s+)")
_CITATION = re.compile(r"\[\d+\]")


def _sentences(line: str) -> Iterator[str]:
    start = 0
    for match in _SENTENCE_END.finditer(line):
        end = match.end()
        if match.group() == "." and _ABBREVIATION.search(line[max(0, end - 8):end]):
            continue
        yield line[start:end].strip()
        start = end
    if tail := line[start:].strip():
        yield tail


def _passage(text: str, title: str, zh: bool) -> Iterator[str]:
    """Keep prose in order. TextExtracts often drops bullets but keeps line breaks."""
    space = "" if zh else " "
    items = []
    intro = ""
    for raw in text.splitlines():
        line = _CITATION.sub("", raw).strip()
        if not line or line.startswith(("http://", "https://", "主条目：", "主條目：", "Main article:")):
            continue

        plain_item = not line.endswith(("：", ":")) and not _SENTENCE_END.search(line)
        if _BULLET.match(line) or plain_item:
            item = _BULLET.sub("", line).strip()
            if item and item not in items:
                items.append(item)
            if len(items) == 3:
                break
            continue

        if items:
            yield _format_list(items, intro, title, zh)
            items = []
            intro = ""

        for sentence in _sentences(line):
            # Drop dangling labels when TextExtracts omits the table below.
            if sentence.endswith(("：", ":")):
                intro = sentence
            elif intro:
                yield intro + space + sentence
                intro = ""
            else:
                yield sentence

    if items:
        yield _format_list(items, intro, title, zh)


def _format_list(items: list[str], intro: str, title: str, zh: bool) -> str:
    if not intro and not title and len(items) == 1:
        return items[0]
    if not intro and title:
        intro = title + ("：" if zh else ":")
    if intro and not zh:
        intro += " "
    if all(_SENTENCE_END.search(item) for item in items):
        return intro + ("" if zh else " ").join(items)
    return intro + ("、" if zh else ", ").join(items) + ("。" if zh else ".")


def _branch(section: WikipediaPageSection, zh: bool) -> Iterator[Iterator[str]]:
    title = section.title.strip()
    heading = convert(title, "zh-cn") if zh else title
    if heading.casefold() in _SKIP_SECTIONS:
        return

    passage = _passage(section.text, title, zh)
    if first := next(passage, None):
        yield chain([first], passage)
    for child in section.sections:
        yield from _branch(child, zh)


def _body(sections: list[WikipediaPageSection], zh: bool) -> Iterator[Iterator[str]]:
    """Visit different topics before taking more subsections from the same branch."""
    branches = deque(_branch(section, zh) for section in sections)
    while branches:
        branch = branches.popleft()
        if passage := next(branch, None):
            yield passage
            branches.append(branch)


def scrape_article(
    summary: str,
    sections: list[WikipediaPageSection],
    language: str,
    max_bytes: int = 2000,
) -> str:
    """Share a UTF-8 byte budget between the lead and up to three sections."""
    zh = language == "zh"
    # With an empty lead wikipedia-api may return the entire markup as summary.
    if sections and summary.lstrip().startswith("=="):
        summary = ""

    passages = [_passage(summary, "", zh)]
    passages.extend(islice(_body(sections, zh), 3))
    paragraphs = [""] * len(passages)
    seen = set()
    left = max_bytes
    fallback = ""

    # Take one sentence per passage each round, preserving order within it.
    active = list(enumerate(passages))
    while active and left > 0:
        pending = []
        for index, passage in active:
            for sentence in passage:
                sentence = convert(sentence, "zh-cn") if zh else sentence
                if sentence not in seen:
                    break
            else:
                continue

            separator = "" if zh else " "
            if not paragraphs[index]:
                separator = "\n" if seen else ""
            cost = len(sentence.encode("utf-8")) + len(separator)
            if cost > left:
                fallback = fallback or sentence
                continue
            paragraphs[index] += separator + sentence
            seen.add(sentence)
            left -= cost
            pending.append((index, passage))
        active = pending

    if seen:
        return "".join(paragraphs)

    # Even the first sentence may exceed the entire budget.
    if fallback and max_bytes >= 3:
        prefix = fallback.encode("utf-8")[:max_bytes - 3].decode("utf-8", "ignore")
        if not zh and " " in prefix:
            prefix = prefix.rsplit(" ", 1)[0]
        return prefix.rstrip() + "…"
    return ""
