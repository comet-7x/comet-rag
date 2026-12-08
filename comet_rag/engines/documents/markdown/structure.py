from __future__ import annotations

import re
from dataclasses import dataclass

from comet_rag.ports.document import DocumentBlock

_ATX_HEADING = re.compile(r"^ {0,3}(?P<marks>#{1,6})(?:[ \t]+(?P<title>.*)|[ \t]*)$")
_ATX_CLOSING = re.compile(r"[ \t]+#+[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(?P<marker>`{3,}|~{3,})(?P<rest>.*)$")
_SETEXT_UNDERLINE = re.compile(r"^ {0,3}(?P<marker>=+|-+)[ \t]*$")

_CONTAINER = re.compile(r"^ {0,3}(?:>|(?:[-+*]|\d{1,9}[.)])(?:[ \t]+|$))")
_THEMATIC = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:_[ \t]*){3,}|(?:-[ \t]*){3,})$")
_HTML_BLOCK = re.compile(
    r"^ {0,3}<(?:!--|/?(?:address|article|aside|blockquote|div|dl|form|h[1-6]|hr|li|ol|"
    r"p|pre|script|section|style|table|ul)(?:[ \t>/]|$))",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class _Heading:
    start: int
    level: int
    title: str


class MarkdownStructureAnalyzer:
    """识别 Markdown 标题区间；代码围栏内的内容不参与标题层级。"""

    def analyze(self, markdown: str, /) -> tuple[DocumentBlock, ...]:
        if not isinstance(markdown, str):
            raise TypeError("markdown 必须是 str")
        if not markdown:
            return ()

        headings = self._headings(markdown)
        if not headings:
            return (DocumentBlock("section", 0, 0, len(markdown)),)

        ranges: list[tuple[int, int, tuple[str, ...]]] = []
        if headings[0].start > 0:
            ranges.append((0, headings[0].start, ()))

        path: list[_Heading] = []
        for index, heading in enumerate(headings):
            # 标题级别可跳跃，栈深不是 Markdown level；先退出同级及更深的祖先。
            while path and path[-1].level >= heading.level:
                path.pop()
            path.append(heading)
            end = (
                headings[index + 1].start
                if index + 1 < len(headings)
                else len(markdown)
            )
            ranges.append((heading.start, end, tuple(item.title for item in path)))

        return tuple(
            DocumentBlock(
                kind="section",
                ordinal=ordinal,
                start_char=start,
                end_char=end,
                heading_path=heading_path,
            )
            for ordinal, (start, end, heading_path) in enumerate(ranges)
            if start < end
        )

    @staticmethod
    def _headings(markdown: str) -> list[_Heading]:
        lines = markdown.splitlines(keepends=True)
        starts: list[int] = []
        cursor = 0
        for line in lines:
            starts.append(cursor)
            cursor += len(line)

        headings: list[_Heading] = []
        fence_char: str | None = None
        fence_length = 0

        paragraph: list[str] = []
        paragraph_start = 0
        container = False
        for index, raw_line in enumerate(lines):
            line = raw_line.rstrip("\r\n")
            fence = _FENCE.match(line)
            if fence_char is not None:
                if (
                    fence is not None
                    and fence.group("marker").startswith(fence_char)
                    and len(fence.group("marker")) >= fence_length
                    and not fence.group("rest").strip()
                ):
                    fence_char = None
                    fence_length = 0
                continue
            if fence is not None:
                paragraph.clear()
                container = False
                marker = fence.group("marker")
                fence_char = marker[0]
                fence_length = len(marker)
                continue

            atx = _ATX_HEADING.match(line)
            if atx is not None:
                paragraph.clear()
                container = False
                title = _ATX_CLOSING.sub("", atx.group("title") or "").strip()
                headings.append(_Heading(starts[index], len(atx.group("marks")), title))
                continue

            if not line.strip():
                paragraph.clear()
                container = False
                continue

            underline = _SETEXT_UNDERLINE.fullmatch(line)
            if underline and paragraph:
                level = 1 if underline.group("marker").startswith("=") else 2
                headings.append(_Heading(paragraph_start, level, " ".join(paragraph)))
                paragraph.clear()
                continue
            if _THEMATIC.fullmatch(line):
                paragraph.clear()
                container = False
                continue
            if _CONTAINER.match(line) or _HTML_BLOCK.match(line):
                paragraph.clear()
                container = True
                continue
            # 引用或列表的惰性续行仍属原来的块。缩进代码也不能开启标题段落。
            if container or (
                not paragraph and line[:4].expandtabs(4).startswith("    ")
            ):
                continue
            if not paragraph:
                paragraph_start = starts[index]
            paragraph.append(line.strip())

        return headings


__all__ = ["MarkdownStructureAnalyzer"]
