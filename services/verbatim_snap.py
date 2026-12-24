"""verbatim 对齐 - 把模型生成的照抄型字段值逐字对齐回原文（平台侧，零模型调用）。

`x-neoflow-verbatim` 字段由模型照常生成文本值，平台在原文中定位它：
NFKC + 去空白后，用 6 字 gram 偏移投票选候选位置（前 3 个），再在候选窗口内
用 difflib 做字符级对齐，取匹配字数最多的一个。

对齐后的输出：
- 只动短的局部改动（两边都不超过 _MAX_EDIT 字）：
  - 模型改动的字（replace）换回原文的字——修 OCR 错字被「纠正」、患者/受试者
    互换、≥ 写法等改写；
  - 只有模型写了、原文没有的字（insert）删除——修子项间补「；」、补句号、bullet
    「一」等；首尾超出匹配区的部分只删标点符号：它只有一侧挨着原文，文字可能是
    模型自己组织的词（如「Ⅲ期研究」的「研究」）；例外：原文此处是空白、值里没有
    空白时，模型的字是替代空白的分隔符——原文是换行则还原换行，行内空白则
    保留模型的分隔符（删掉会把两项粘成一串）；
- 更长的改动保留模型的字：那是内容（值跨两处原文时窗口外的条目、模型换了说法），
  删或换都会静默丢内容；
- 原文有、模型跳过的字（delete）不补回——模型常有意跳过页眉标题等整行，补回会
  把它们夹进值里；同理，被替换的原文是整行或跨行时不带进原文，接缝保留模型的字
  （模型把不相邻的条目用「；」等连起来时，分隔符不丢）；
- 值的空白与换行版式保留模型的。

与原文重合（长度 ≥3 的相等片段字数 / 值字数）不足 min_coverage 的值视为非照抄
（概括、改写、模板拼接），原样返回。去空白后不足 GRAM 字的短值不对齐。

本模块是纯函数：无 IO、无第三方依赖。
"""

import difflib
import unicodedata
from collections import Counter, defaultdict
from typing import Dict, List, Optional, Tuple

GRAM = 6
DEFAULT_MIN_COVERAGE = 0.85
_BUCKET = 20
_WINDOW_MARGIN = 200
_CANDIDATES = 3
_MIN_EQUAL_RUN = 3
# 只动这么短的局部改动(实测修复全是 1~2 字);更长的是内容,动了就是静默丢内容。
_MAX_EDIT = 2


def _normalized(text: str) -> Tuple[str, List[int]]:
    """NFKC + 去空白；返回规范串和每个规范字符对应的原串下标。"""
    chars: List[str] = []
    index: List[int] = []
    for position, ch in enumerate(text):
        for folded in unicodedata.normalize("NFKC", ch):
            if not folded.isspace():
                chars.append(folded)
                index.append(position)
    return "".join(chars), index


def _symbols(text: str) -> bool:
    """全是标点/符号(Unicode P*/S* 类)。"""
    return all(unicodedata.category(ch)[0] in "PS" for ch in text)


class SourceText:
    """一份原文的对齐索引（构建一次，多个字段复用）。"""

    def __init__(self, text: str):
        self.text = text
        self.normalized, self._index = _normalized(text)
        self._grams: Dict[str, List[int]] = defaultdict(list)
        for start in range(len(self.normalized) - GRAM + 1):
            self._grams[self.normalized[start:start + GRAM]].append(start)

    def snap(
        self, value: str, min_coverage: float = DEFAULT_MIN_COVERAGE
    ) -> Tuple[Optional[str], float]:
        """返回 (对齐后的值, 重合比例)；不对齐时值为 None。"""
        nv, value_index = _normalized(value)
        if len(nv) < GRAM:
            return None, 0.0
        votes: Counter = Counter()
        for offset in range(len(nv) - GRAM + 1):
            for position in self._grams.get(nv[offset:offset + GRAM], ()):
                votes[(position - offset) // _BUCKET] += 1
        best = None
        for bucket, _ in votes.most_common(_CANDIDATES):
            start = max(0, bucket * _BUCKET - _WINDOW_MARGIN)
            window = self.normalized[start:bucket * _BUCKET + len(nv) + _WINDOW_MARGIN]
            ops = difflib.SequenceMatcher(None, window, nv, autojunk=False).get_opcodes()
            matched = sum(
                a1 - a0 for tag, a0, a1, _, _ in ops
                if tag == "equal" and a1 - a0 >= _MIN_EQUAL_RUN
            )
            if best is None or matched > best[0]:
                best = (matched, start, ops)
        if best is None:
            return None, 0.0
        matched, start, ops = best
        coverage = matched / len(nv)
        equal = [op for op in ops if op[0] == "equal" and op[2] - op[1] >= _MIN_EQUAL_RUN]
        if coverage < min_coverage or not equal:
            return None, coverage
        first, last = equal[0][3], equal[-1][4]

        def source_chars(a0: int, a1: int) -> Optional[str]:
            positions = sorted({self._index[start + a] for a in range(a0, a1)})
            lo, hi = positions[0], positions[-1]
            whole_line = (
                self.text[:lo].rstrip(" \t")[-1:] in ("", "\n")
                and self.text[hi + 1:].lstrip(" \t")[:1] in ("", "\n")
            )
            if whole_line or "\n" in self.text[lo:hi + 1]:
                # 被替换的原文是整行或跨行:模型跳过了这段原文,在接缝处写了
                # 自己的字(如把不相邻的条目用「；」连起来)。不带进跳过的原文,
                # 接缝保留模型的字(None)。
                return None
            return "".join(self.text[p] for p in positions)

        def whitespace_gap(a0: int, b0: int, b1: int) -> Optional[str]:
            # 原文这两个字之间是空白、值里没有空白:模型把空白分隔换成了标点
            # (「；」等),返回原文的这段空白;不是这种替换返回 None。
            lo, hi = self._index[start + a0 - 1], self._index[start + a0]
            gap = self.text[lo + 1:hi]
            if not any(ch.isspace() for ch in gap):
                return None
            if any(ch.isspace() for ch in value[value_index[b0 - 1] + 1:value_index[b1]]):
                return None
            return gap

        emit: Dict[int, str] = {}
        if first <= _MAX_EDIT and _symbols(nv[:first]):
            emit.update({k: "" for k in range(0, first)})
        if len(nv) - last <= _MAX_EDIT and _symbols(nv[last:]):
            emit.update({k: "" for k in range(last, len(nv))})
        for tag, a0, a1, b0, b1 in ops:
            if b1 <= first or b0 >= last:
                continue
            if tag == "insert" and b1 - b0 <= _MAX_EDIT:
                gap = whitespace_gap(a0, b0, b1)
                if gap is None:
                    emit.update({k: "" for k in range(b0, b1)})
                elif "\n" in gap:
                    emit[b0] = "\n"
                    emit.update({k: "" for k in range(b0 + 1, b1)})
            elif tag == "replace" and a1 - a0 <= _MAX_EDIT and b1 - b0 <= _MAX_EDIT:
                replacement = source_chars(a0, a1)
                if replacement is not None:
                    emit[b0] = replacement
                    emit.update({k: "" for k in range(b0 + 1, b1)})
        first_of_char: Dict[int, int] = {}
        for k, position in enumerate(value_index):
            first_of_char.setdefault(position, k)
        out: List[str] = []
        for position, ch in enumerate(value):
            if ch.isspace():
                out.append(ch)
                continue
            k = first_of_char.get(position)
            if k is not None:
                out.append(emit.get(k, ch))
        return "".join(out).strip(), coverage
