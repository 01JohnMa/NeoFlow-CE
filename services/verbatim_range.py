"""逐字字段的块范围 → 正文：核对模型抄的首尾文字，再从原文切出。纯函数，无 IO。

模型对 `x-neoflow-verbatim` 字段只回四项：start/end 块编号，以及开头、结尾各抄十来个字
（start_text/end_text）。块编号单独不可靠：编号写错不会报错，只会切出半截或多出下一节；
首尾块里还可能混着别的内容（最后一条和下一节标题常在同一块）。抄下来的文字同时用来
核对编号和裁掉首尾多余的部分：

- 首尾文字在所指的块里 → 从那里切；
- 不在、但在给模型看过的原文里恰好出现一次（或只有一处在所指块的前后一页内）→ 以文字为准，改用那个位置；
- 找不到或出现多次 → 失败，由调用方让模型改抄全文。

切的是模型看到的正文（调用方传入渲染用的块正文），不是块的原始字段，公式符号等写法一致。
"""

import re
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from services.verbatim_slicer import BAD_ORDER, EMPTY_SLICE, UNKNOWN_BLOCK, VerbatimSliceError
from services.verbatim_snap import _normalized

ANCHOR_MISSING = "anchor_missing"
ANCHOR_NOT_FOUND = "anchor_not_found"
OUTSIDE_VISIBLE = "outside_visible_source"

# 同一行文字在这么多页的同一高度出现，就是没被解析器认成页眉页脚的重复行。
_RUNNING_PAGES = 3
_RUNNING_SHIFT = 0.03
_ENUMERATOR = re.compile(r"[（(]?(?:\d{1,3}|[A-Za-z]|[①-⑳]|[一二三四五六七八九十]{1,3})[)）.、．:：]?\s*")
# 判断一段现成文字是不是照抄时，首尾各取这么多字去定位，和要求模型抄的上限一致。
_ANCHOR_CHARS = 15
_COPY_RATIO = 0.97
_BLOCK_PAGE = re.compile(r"p(\d+)-")
_CLOSING = "。；;.．!！?？)）]】」』”\""


@dataclass(frozen=True)
class RangeBlock:
    """一个正文块：body 是模型看到的文字；height 是块中心在页面上的相对高度，未知为 None。"""

    id: str
    page_no: int
    body: str
    height: Optional[float] = None


class RangeSource:
    """一次回答里所有逐字字段共用的原文索引；blocks 按文档顺序、不含页眉页脚。"""

    def __init__(self, blocks: Sequence[RangeBlock], visible: Optional[set] = None):
        self.blocks = [block for block in blocks if block.body]
        self._position = {block.id: number for number, block in enumerate(self.blocks)}
        self._visible = visible
        self._running = _running_blocks(self.blocks)
        chars: List[str] = []
        self._where: List[Tuple[int, int]] = []  # 规范化后每个字 → (第几块, 块内下标)
        for number, block in enumerate(self.blocks):
            if visible is not None and block.id not in visible:
                chars.append("\0")  # 没给模型看过的块不参与匹配，也不让匹配跨过去
                self._where.append((number, 0))
                continue
            text, index = _normalized(block.body)
            chars.append(text)
            self._where.extend((number, position) for position in index)
        self._text = "".join(chars)

    def slice(self, answer: Mapping[str, Any]) -> Tuple[str, List[str], bool]:
        """返回 (正文, 贡献正文的块编号, 编号是否被首尾文字纠正过)；失败抛 VerbatimSliceError。"""
        first, first_moved = self._locate(answer, "start")
        last, last_moved = self._locate(answer, "end")
        if first > last:
            raise VerbatimSliceError(BAD_ORDER)
        (start, start_char), (end, end_char) = first, last
        used = [
            number for number in range(start, end + 1)
            if number in (start, end) or number not in self._running
        ]
        if self._visible is not None and not {self.blocks[number].id for number in used} <= self._visible:
            raise VerbatimSliceError(OUTSIDE_VISIBLE)
        parts = []
        for number in used:
            body = self.blocks[number].body
            left = _with_enumerator(body, start_char) if number == start else 0
            right = _with_closing(body, end_char + 1) if number == end else len(body)
            parts.append(body[left:right])
        text = "\n".join(parts).strip()
        if not text:
            raise VerbatimSliceError(EMPTY_SLICE)
        return text, [self.blocks[number].id for number in used], first_moved or last_moved

    def has_copy(self, text: str) -> bool:
        """text 是不是原文里连续的一段：按同一套首尾定位切一次，切出来和它基本一致才算。"""
        wanted, _ = _normalized(text)
        if not wanted:
            return False
        if wanted in self._text:
            return True
        head, tail = wanted[:_ANCHOR_CHARS], wanted[-_ANCHOR_CHARS:]
        for start in {hit[0] for hit in self._hits(head, 0)}:
            for end in {hit[0] for hit in self._hits(tail, len(tail) - 1)}:
                try:
                    cut, _, _ = self.slice({
                        "start": self.blocks[start].id, "start_text": head,
                        "end": self.blocks[end].id, "end_text": tail,
                    })
                except VerbatimSliceError:
                    continue
                if _same_text(wanted, _normalized(cut)[0]):
                    return True
        return False

    def _hits(self, anchor: str, edge: int) -> List[Tuple[int, int]]:
        """anchor 在原文每次出现时，它第 edge 个字的位置。"""
        hits, begin = [], self._text.find(anchor)
        while begin >= 0:
            hits.append(self._where[begin + edge])
            begin = self._text.find(anchor, begin + 1)
        return hits

    def _locate(self, answer: Mapping[str, Any], side: str) -> Tuple[Tuple[int, int], bool]:
        """首（尾）文字的第一个（最后一个）字在原文的位置。"""
        anchor, _ = _normalized(str(answer.get(f"{side}_text") or ""))
        if not anchor:
            raise VerbatimSliceError(ANCHOR_MISSING, side)
        edge = 0 if side == "start" else len(anchor) - 1
        hits = self._hits(anchor, edge)
        block_id = str(answer.get(side) or "").strip("[]")
        named = self._position.get(block_id)
        inside = [hit for hit in hits if hit[0] == named]
        if inside:
            return (inside[0] if side == "start" else inside[-1]), False
        page = _BLOCK_PAGE.match(block_id)
        if len(hits) > 1 and page:
            # 同样的话在摘要和正文里各有一处时，编号只差一两块（或不存在），页码仍说明了是哪一处。
            hits = [hit for hit in hits if abs(self.blocks[hit[0]].page_no - int(page.group(1))) <= 1]
        if len(hits) == 1:
            return hits[0], True
        raise VerbatimSliceError(UNKNOWN_BLOCK if named is None and not hits else ANCHOR_NOT_FOUND, side)


def _same_text(left: str, right: str) -> bool:
    if min(len(left), len(right)) < _COPY_RATIO * max(len(left), len(right)):
        return False
    matcher = SequenceMatcher(None, left, right, autojunk=False)
    return matcher.quick_ratio() >= _COPY_RATIO and matcher.ratio() >= _COPY_RATIO


def _running_blocks(blocks: Sequence[RangeBlock]) -> set:
    """在至少 _RUNNING_PAGES 页的同一高度重复出现的块（按位置编号）。"""
    seen: Dict[str, List[Tuple[int, int, float]]] = defaultdict(list)
    for number, block in enumerate(blocks):
        if block.height is not None:
            seen[_normalized(block.body)[0]].append((number, block.page_no, block.height))
    running = set()
    for same in seen.values():
        for number, _, height in same:
            pages = {page for _, page, other in same if abs(other - height) <= _RUNNING_SHIFT}
            if len(pages) >= _RUNNING_PAGES:
                running.add(number)
    return running


def _with_enumerator(body: str, start: int) -> int:
    """模型抄开头时漏了「1.」这类编号：同一行前面只有编号就一并带上。"""
    line = body.rfind("\n", 0, start) + 1
    return line if _ENUMERATOR.fullmatch(body[line:start].lstrip()) else start


def _with_closing(body: str, end: int) -> int:
    """模型抄结尾时漏了句末标点：紧跟着的收尾标点一并带上。"""
    while end < len(body) and body[end] in _CLOSING:
        end += 1
    return end
