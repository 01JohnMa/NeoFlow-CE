"""比对：逐字找出两份文档哪里不同，给出改前、改后和两边的位置（ADR-0051）。

全部由程序算，不调用模型。先把两份文档各自摊成一串词（汉字一字一词，英文和数字整段一词，□ % ≥ 这类符号也算词），
分段、换行、分页的差别因此不算改动；标点单独统计，不混进内容改动里。
"""

import re
import unicodedata
from bisect import bisect_left
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Iterator, Optional

from services.document_review import ReviewDocument
from services.evidence_grounding import block_page_boxes
from services.extract_service import _block_body, _ordered_blocks
from services.parse_result import PAGE_DECORATION_BLOCK_TYPES
from services.quote_boxes import QuoteBox, narrow_boxes

# 连续这么多个词在两边都只出现一次，才当作对齐用的锚点（同 patience diff 的“唯一行”）。
ANCHOR_WORDS = 8
# 锚点之间还剩这么多词对不上时，缩短锚点再找一遍，避免逐字比对变慢。
LARGE_GAP = 2_000
# 两处改动之间只隔着这么几个没变的词，读起来是同一处改动。
JOIN_WORDS = 4
# 删掉的整段在别处原样出现，至少这么长才算“移动”。
MOVED_WORDS = 15
# 表格上下紧挨着的一行，有的解析会并进表格当标题；离表格这么近（页高比例）就认为没有移动。
NEAR_TABLE = 0.03
CONTEXT_CHARS = 24
MAX_TEXT_CHARS = 2_000

_SUPERSCRIPT = "⁰¹²³⁴-⁹"
# 依次是：数字的指数（10²、10^2，和 102 不是一回事）、数字、字母、其他上标（m² 等于 m2）、符号。
_WORD = re.compile(rf"(?<=\d)(?:\^\s*[-+−]?\d+|[⁺⁻]?[{_SUPERSCRIPT}]+)|[-−－]?\d+(?:[.,]\d+)*"
                   rf"|[^\W\d_{_SUPERSCRIPT}]+|[{_SUPERSCRIPT}]+|[^\w\s]")
# 数字前面的减号接在这些后面是连接号，不是负号：GB-175、2026-03-01、3 -5、10℃-20℃、一月-3月。
_SUPERSCRIPTS = frozenset("⁰¹²³⁴⁵⁶⁷⁸⁹")
_HYPHEN_AFTER = re.compile(r"(?:[A-Za-z]|[\d一二三四五六七八九十百]\s*[\u3400-\u9fff]{0,2}[%‰℃°]?\s*)$")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_LATIN = re.compile(r"[^\W\d_\u3400-\u9fff\uf900-\ufaff]+")
_CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
_NUMBER = re.compile(r"[\d%‰‱<>±≤≥]|[壹贰叁肆伍陆柒捌玖拾佰仟万亿]")
_SCANNED = frozenset({"ocr", "vlm"})


class CompareError(Exception):
    """比对失败；``str(exc)`` 直接给用户看。"""


@dataclass(frozen=True)
class _Word:
    text: str
    block: int
    start: int
    end: int
    # 在表格里时是 (行, 列)。
    cell: Optional[tuple[int, int]] = None


@dataclass
class _Block:
    page: int
    body: str
    box: Optional[list[float]]
    scanned: bool
    table: bool


class _Side:
    """一份文档摊平后的词，和每个词在原文块里的位置。页眉、页脚、页码不参与比对。"""

    def __init__(self, document: ReviewDocument):
        self.document = document
        self.blocks: list[_Block] = []
        self.words: list[_Word] = []
        # 结果里每个位置和它对应的文字，最后一起把框收窄到这些字。
        self.marks: list[tuple[dict, QuoteBox]] = []
        # 框里还有别的字、说不准这些字具体在哪的位置。
        self.loose: set[int] = set()
        boxes = block_page_boxes(document.parse_data)
        pages = sorted(document.parse_data.get("pages") or [], key=lambda page: int(page["page_no"]))
        coverage = (document.parse_data.get("engine") or {}).get("coverage") or {}
        self.page_count = max([int(page["page_no"]) for page in pages] + [coverage.get("expected_page_count") or 0])
        read: set[int] = set()
        for page in pages:
            for block in _ordered_blocks(page):
                body = _block_body(block)
                if body:
                    read.add(int(page["page_no"]))
                if not body or block.get("type") in PAGE_DECORATION_BLOCK_TYPES:
                    continue
                index = len(self.blocks)
                self.blocks.append(_Block(int(page["page_no"]), body, boxes.get(block.get("id")), block.get("source") in _SCANNED,
                    block.get("type") == "table"))
                self.words.extend(_words(body, index, table=self.blocks[index].table))
        # 没读出文字的页比不了，要说出来，不然“内容相同”就是假的。
        self.unread_pages = [number for number in range(1, self.page_count + 1) if number not in read]

    def narrow(self) -> None:
        boxes = narrow_boxes(self.document.file_path, [quote for _, quote in self.marks])
        for (place, quote), box in zip(self.marks, boxes):
            place["box"] = box
            if box and box != list(quote.box or ()):
                self.loose.discard(id(place))

    def same_block(self, index: int, following: int) -> bool:
        return 0 <= index and following < len(self.words) and self.words[index].block == self.words[following].block

    def joined(self, start: int, end: int) -> str:
        """这些词连起来的样子。只有英文单词之间的空格不算：PDF 里取出的英文常丢空格（permonth / per month）。"""
        parts = []
        for index in range(start, end):
            text = self.words[index].text
            if index > start and not (_LATIN.fullmatch(text) and _LATIN.fullmatch(self.words[index - 1].text)
                                      and self.words[index].cell == self.words[index - 1].cell and not self.gap(index - 1)):
                parts.append(" ")
            parts.append(text)
        return "".join(parts)

    def text(self, start: int, end: int) -> str:
        """这些词覆盖的原文，跨块时换行。"""
        parts = []
        for block, first, last in self.spans(start, end):
            parts.append(self.blocks[block].body[first:last])
        return "\n".join(parts)

    def spans(self, start: int, end: int) -> Iterator[tuple[int, int, int]]:
        """(块, 起, 止)，一块一段。"""
        position = start
        while position < end:
            block = self.words[position].block
            last = position
            while last + 1 < end and self.words[last + 1].block == block:
                last += 1
            yield block, self.words[position].start, self.words[last].end
            position = last + 1

    def boundary(self, index: int) -> int:
        """第 index 个词前面断得有多干净：段首 3，句首 2，标点后 1。"""
        if index <= 0 or index >= len(self.words):
            return 3
        word, previous = self.words[index], self.words[index - 1]
        if word.block != previous.block:
            return 3
        between = self.blocks[word.block].body[previous.end:word.start]
        return 3 if "\n" in between else 2 if re.search(r"[。；;.!?！？]", between) else 1 if between.strip() else 0

    def sentences(self, start: int, end: int) -> list[tuple[int, int]]:
        cuts = [start, *(index for index in range(start + 1, end) if self.boundary(index) >= 2), end]
        return list(zip(cuts, cuts[1:]))

    def before(self, index: int) -> str:
        """第 index 个词前面、同一块里的一小段原文。"""
        if index < len(self.words):
            word = self.words[index]
            body, at = self.blocks[word.block].body, word.start
        elif self.words:
            word = self.words[-1]
            body, at = self.blocks[word.block].body, word.end
        else:
            return ""
        return body[max(0, at - CONTEXT_CHARS):at].split("\n")[-1]

    def after(self, index: int) -> str:
        if not 0 < index <= len(self.words):
            return ""
        word = self.words[index - 1]
        return self.blocks[word.block].body[word.end:word.end + CONTEXT_CHARS].split("\n")[0]

    def gap(self, index: int) -> str:
        """第 index 个词和后一个词之间的标点，跨段也算；-1 是全文开头，最后一个词之后是全文结尾。"""
        first, start = (self.words[index].block, self.words[index].end) if index >= 0 else (0, 0)
        if index + 1 < len(self.words):
            last, end = self.words[index + 1].block, self.words[index + 1].start
        else:
            last, end = len(self.blocks) - 1, len(self.blocks[-1].body)
        if first == last:
            between = self.blocks[first].body[start:end]
        else:
            between = "".join((self.blocks[first].body[start:], *(block.body for block in self.blocks[first + 1:last]),
                               self.blocks[last].body[:end]))
        if not between.strip():
            return ""
        return "".join(char for char in unicodedata.normalize("NFKC", between) if not char.isspace() and char not in "|_^")


def _words(body: str, block: int, *, table: bool) -> Iterator[_Word]:
    # 逐字符做 NFKC 会改变长度，按原串切词、只对词面归一，位置才对得上原文。
    row = column = seen = 0
    for match in _WORD.finditer(body):
        text, start = match.group(), match.start()
        cell = None
        if table:
            between = body[seen:start]
            if "\n" in between:
                row, column = row + between.count("\n"), 0
                between = between.rsplit("\n", 1)[1]
            column, seen = column + between.count("\t"), start
            cell = (row, column)
        if text[-1] in _SUPERSCRIPTS or text[0] == "^" and len(text) > 1:
            digits = unicodedata.normalize("NFKC", text).replace("−", "-").replace("^", "").replace(" ", "")
            yield _Word(f"^{digits}" if start and body[start - 1].isdecimal() else digits, block, start, match.end(), cell)
            continue
        if not text[-1].isalnum():
            if text != "^" and (text in "%％‰‱" or unicodedata.category(text).startswith("S")):
                yield _Word(unicodedata.normalize("NFKC", text), block, start, start + 1, cell)
            continue
        if text[0] in "-−－" and _HYPHEN_AFTER.search(body, max(0, start - 8), start):
            text, start = text[1:], start + 1
        position = 0
        while position < len(text):
            end = position + 1
            if not _CJK.match(text[position]):
                while end < len(text) and not _CJK.match(text[end]):
                    end += 1
            face = unicodedata.normalize("NFKC", text[position:end]).replace("−", "-")
            yield _Word(_THOUSANDS.sub("", face), block, start + position, start + end, cell)
            position = end


def compare_documents(*, before: ReviewDocument, after: ReviewDocument) -> dict:
    old, new = _Side(before), _Side(after)
    for side in (old, new):
        if not side.words:
            raise CompareError(f"「{side.document.name}」里没有读到文字，无法比对")
    old_words, new_words = [word.text for word in old.words], [word.text for word in new.words]
    matches = list(_matches(old_words, new_words, 0, len(old_words), 0, len(new_words), ANCHOR_WORDS))
    edits = _join(_slide_all(_edits(matches, len(old_words), len(new_words)), old, new))

    def differs(edit) -> bool:
        return old.joined(edit[0], edit[1]) != new.joined(edit[2], edit[3])

    edits = list(filter(differs, edits))
    following = [edit[0::2] for edit in edits[1:]] + [(len(old_words), len(new_words))]
    edits = [piece for edit, limit in zip(edits, following)
             for piece in _split_replacement(edit, limit, old, new) if differs(piece)]
    moves = _moves(edits, old_words, new_words)
    cells = _moved_cells(matches, edits, old, new)
    parts = [("moved", move) for move in moves + cells]
    for edit in _without(edits, moves):
        kind = "changed" if edit[0] < edit[1] and edit[2] < edit[3] else "removed" if edit[0] < edit[1] else "added"
        parts.append((kind, edit))
    # 按新文档的顺序列；移动的列在它原来的位置。
    parts.sort(key=lambda part: part[1][:3])
    changes = [(_change(kind, old, new, edit[:2], edit[2:]), edit in cells) for kind, edit in parts]
    for side in (old, new):
        side.narrow()
    loose = old.loose | new.loose
    changes = [change for change, cell in changes if cell or not _same_spot(change, loose)]
    for change in changes:
        del change["in_table"]
    punctuation = _punctuation(matches, moves, old, new)
    counts = {kind: sum(change["type"] == kind for change in changes) for kind in ("changed", "added", "removed", "moved")}
    return {
        "documents": [
            {"document_id": side.document.document_id, "name": side.document.name, "page_count": side.page_count,
             "unread_pages": side.unread_pages}
            for side in (old, new)
        ],
        "summary": {**counts, "punctuation": len(punctuation)},
        "changes": changes,
        "punctuation": punctuation,
    }


def _matches(a: list[str], b: list[str], a1: int, a2: int, b1: int, b2: int, size: int) -> Iterator[tuple[int, int, int]]:
    """两边相同的连续词 (a 起, b 起, 长度)，按顺序、不重叠。"""
    while a1 < a2 and b1 < b2 and a[a1] == b[b1]:
        length = 1
        while a1 + length < a2 and b1 + length < b2 and a[a1 + length] == b[b1 + length]:
            length += 1
        yield a1, b1, length
        a1, b1 = a1 + length, b1 + length
    # 尾部相同的先对上：表格里成百行一样时，中间那几处改动才不会错位成一大片。
    tail = 0
    while a1 < a2 - tail and b1 < b2 - tail and a[a2 - tail - 1] == b[b2 - tail - 1]:
        tail += 1
    if tail:
        yield from _matches(a, b, a1, a2 - tail, b1, b2 - tail, size)
        yield a2 - tail, b2 - tail, tail
        return
    if a1 >= a2 or b1 >= b2:
        return
    if (a2 - a1) * (b2 - b1) <= LARGE_GAP * LARGE_GAP // 16:
        yield from _small(a, b, a1, a2, b1, b2)
        return
    anchors = _anchors(a, b, a1, a2, b1, b2, size)
    if not anchors:
        # 连两个词的唯一组合都没有，就是整片换掉了，逐字去凑没有意义，也很慢。
        if size > 2:
            yield from _matches(a, b, a1, a2, b1, b2, size // 2)
        return
    for x, y, length in anchors:
        yield from _matches(a, b, a1, x, b1, y, size)
        yield x, y, length
        a1, b1 = x + length, y + length
    yield from _matches(a, b, a1, a2, b1, b2, size)


def _small(a, b, a1, a2, b1, b2) -> Iterator[tuple[int, int, int]]:
    for block in SequenceMatcher(None, a[a1:a2], b[b1:b2], autojunk=False).get_matching_blocks():
        if block.size:
            yield a1 + block.a, b1 + block.b, block.size


def _anchors(a, b, a1, a2, b1, b2, size) -> list[tuple[int, int, int]]:
    """两边都只出现一次的词组里，顺序一致的最长一列；再向两头延伸。"""
    def unique(words: list[str], start: int, end: int) -> dict[tuple, int]:
        seen: dict[tuple, int] = {}
        for position in range(start, end - size + 1):
            key = tuple(words[position:position + size])
            seen[key] = -1 if key in seen else position
        return {key: position for key, position in seen.items() if position >= 0}

    left, right = unique(a, a1, a2), unique(b, b1, b2)
    pairs = sorted((position, right[key]) for key, position in left.items() if key in right)
    # 最长递增子序列：交叉的锚点（整段移动过）只留多数。
    tails: list[int] = []
    last: list[int] = []
    previous = [-1] * len(pairs)
    for index, (_, y) in enumerate(pairs):
        slot = bisect_left(tails, y)
        previous[index] = last[slot - 1] if slot else -1
        if slot == len(tails):
            tails.append(y)
            last.append(index)
        else:
            tails[slot], last[slot] = y, index
    chain = []
    index = last[-1] if last else -1
    while index >= 0:
        chain.append(pairs[index])
        index = previous[index]
    anchors: list[tuple[int, int, int]] = []
    low_a, low_b = a1, b1
    for x, y in reversed(chain):
        if x < low_a or y < low_b:
            continue
        start, end = 0, size
        while x + start > low_a and y + start > low_b and a[x + start - 1] == b[y + start - 1]:
            start -= 1
        while x + end < a2 and y + end < b2 and a[x + end] == b[y + end]:
            end += 1
        anchors.append((x + start, y + start, end - start))
        low_a, low_b = x + end, y + end
    return anchors


def _edits(matches, a_length: int, b_length: int) -> list[tuple[int, int, int, int]]:
    edits = []
    x = y = 0
    for a, b, length in [*matches, (a_length, b_length, 0)]:
        if a > x or b > y:
            edits.append((x, a, y, b))
        x, y = a + length, b + length
    return edits


def _slide_all(edits, old: _Side, new: _Side) -> Iterator[tuple[int, int, int, int]]:
    """逐处挪边界，挪不过相邻的改动：越过去就把那一处盖掉了。"""
    end = 0
    for index, edit in enumerate(edits):
        following = edits[index + 1][0] if index + 1 < len(edits) else len(old.words) + 1
        slid = _slide(edit, edit[0] - end - (index > 0), following - edit[1] - 1, old, new)
        end = slid[1]
        yield slid


def _slide(edit, back: int, forward: int, old: _Side, new: _Side):
    """整段增删的边界有好几种切法（下一段开头相同时尤其常见），挪到句首或段首，读起来才是完整的一句。

    back、forward 是最多能往前、往后挪几个词。"""
    i1, i2, j1, j2 = edit
    if i1 < i2 and j1 < j2:
        return edit
    side, start, end = (old, i1, i2) if i1 < i2 else (new, j1, j2)
    words = side.words
    best, best_score, shift = 0, side.boundary(start), 0
    while start + shift > 0 and words[start + shift - 1].text == words[end + shift - 1].text and shift > -min(end - start, back):
        shift -= 1
        if (score := side.boundary(start + shift)) > best_score:
            best, best_score = shift, score
    shift = 0
    while end + shift < len(words) and words[start + shift].text == words[end + shift].text and shift < min(end - start, forward):
        shift += 1
        if (score := side.boundary(start + shift)) > best_score:
            best, best_score = shift, score
    return i1 + best, i2 + best, j1 + best, j2 + best


def _split_replacement(edit, limit: tuple[int, int], old: _Side, new: _Side) -> list[tuple[int, int, int, int]]:
    """一侧只改了几个字、另一侧却跨了几句（改了比例，又删掉后面整条）：改的和删的分开列。"""
    i1, i2, j1, j2 = edit
    if i1 == i2 or j1 == j2:
        return [edit]
    pieces = [side.sentences(start, end) for side, start, end in ((old, i1, i2), (new, j1, j2))]
    if min(map(len, pieces)) != 1 or max(map(len, pieces)) == 1:
        return [edit]
    longer = 0 if len(pieces[0]) > 1 else 1
    (start, end), = pieces[1 - longer]
    first, last = pieces[longer][0], pieces[longer][-1]
    # 短的那句接着哪一头：看长短更接近头一句还是末一句。
    at_front = abs(first[1] - first[0] - (end - start)) <= abs(last[1] - last[0] - (end - start))
    if at_front:
        # “5%。……税率 13%” 改成 “10%”：% 跟着哪个数都对得上，跟着头一句的 5 才读得通。
        sides = (old, new) if longer == 0 else (new, old)
        at, stop = (edit[1], edit[3]) if longer == 0 else (edit[3], edit[1]), limit if longer == 0 else limit[::-1]
        tail = first[1] - first[0] - (end - start)
        same = [[word.text for word in side.words[position:position + tail]]
                for side, position in ((sides[0], first[1] - tail), (sides[0], at[0]), (sides[1], at[1]))]
        if tail > 0 and at[0] + tail <= stop[0] and at[1] + tail <= stop[1] and same[0] == same[1] == same[2]:
            cuts = [((first[0], first[1] - tail), (start, end)), ((first[1], at[0] + tail), (end + tail, end + tail))]
            return [(*a, *b) if longer == 0 else (*b, *a) for a, b in cuts]
    paired = first if at_front else last
    rest = (first[1], last[1]) if at_front else (first[0], last[0])
    gap = (end, end) if at_front else (start, start)
    cuts = [(paired, (start, end)), (rest, gap)]
    if not at_front:
        cuts.reverse()
    return [(*a, *b) if longer == 0 else (*b, *a) for a, b in cuts]


def _same_spot(change: dict, loose: set[int]) -> bool:
    """“移动”的两边其实在同一页的同一处：只是两份文件的读取顺序不同，不是真的移动过。

    说不准字在哪（框里还有别的字）就不下这个判断，照报移动。"""
    if change["type"] != "moved":
        return False
    before, after = change["before"]["places"], change["after"]["places"]
    if len(before) != 1 or len(after) != 1 or before[0]["page"] != after[0]["page"]:
        return False
    a, b = before[0]["box"], after[0]["box"]
    if not a or not b:
        return False
    across = min(a[2], b[2]) - max(a[0], b[0])
    down = min(a[3], b[3]) - max(a[1], b[1])
    in_table = change["in_table"]
    if in_table[0] != in_table[1]:
        # 表格上下紧挨着的一行，一边并进了表格：表格那边的框是整张表，只要求另一边说得准。
        outside = before[0] if in_table[1] else after[0]
        return id(outside) not in loose and across > 0 and down > -NEAR_TABLE
    if id(before[0]) in loose or id(after[0]) in loose or across <= 0 or down <= 0:
        return False
    areas = [(box[2] - box[0]) * (box[3] - box[1]) for box in (a, b)]
    return across * down > (sum(areas) - across * down) / 2


def _moved_cells(matches, edits, old: _Side, new: _Side) -> list[tuple[int, int, int, int]]:
    """表格里字没变、只是换了一列的格子，例如 √ 从“合格”挪到“不合格”。

    表头或这一行的头一格对不上时，是两份文件切列的方式不同，不判断。"""
    aligned: dict[tuple[int, int], bool] = {}
    row, row_aligned = None, False
    found: list[tuple[int, int, int, int]] = []
    for a, b, length in matches:
        for x, y in zip(range(a, a + length), range(b, b + length)):
            left, right = old.words[x], new.words[y]
            if left.cell is None or right.cell is None:
                continue
            tables, same = (left.block, right.block), left.cell[1] == right.cell[1]
            if row != (*tables, left.cell[0], right.cell[0]):
                row, row_aligned = (*tables, left.cell[0], right.cell[0]), same
            if left.cell[0] == 0 or right.cell[0] == 0:
                aligned[tables] = aligned.get(tables, True) and same and left.cell[0] == right.cell[0]
            elif not same and row_aligned and aligned.get(tables):
                if found and found[-1][1] == x and found[-1][3] == y and old.words[x - 1].cell == left.cell:
                    found[-1] = (found[-1][0], x + 1, found[-1][2], y + 1)
                else:
                    found.append((x, x + 1, y, y + 1))
    return [cell for cell in found if not any(edit[0] <= cell[0] < edit[1] for edit in edits)]


def _join(edits):
    """中间只隔几个没变的词、而且比两边的改动都短时，并成一处。"""
    joined: list[tuple[int, int, int, int]] = []
    for edit in edits:
        if joined:
            i1, i2, j1, j2 = joined[-1]
            same = edit[0] - i2
            size = min(max(i2 - i1, j2 - j1), max(edit[1] - edit[0], edit[3] - edit[2]))
            if same <= JOIN_WORDS and same <= size:
                joined[-1] = (i1, edit[1], j1, edit[3])
                continue
        joined.append(edit)
    return joined


def _moves(edits, a: list[str], b: list[str]) -> list[tuple[int, int, int, int]]:
    """从一处删掉、在另一处原样出现的长段。"""
    places: dict[tuple, int] = {}
    owner = {}
    for number, (_, _, j1, j2) in enumerate(edits):
        for y in range(j1, j2 - ANCHOR_WORDS + 1):
            places.setdefault(tuple(b[y:y + ANCHOR_WORDS]), y)
            owner[y] = number
    moves = []
    taken: set[int] = set()
    for i1, i2, _, _ in edits:
        x = i1
        while x <= i2 - MOVED_WORDS:
            y = places.get(tuple(a[x:x + ANCHOR_WORDS]))
            length = 0
            if y is not None:
                end = edits[owner[y]][3]
                while x + length < i2 and y + length < end and a[x + length] == b[y + length] and y + length not in taken:
                    length += 1
            if length >= MOVED_WORDS:
                moves.append((x, x + length, y, y + length))
                taken.update(range(y, y + length))
                x += length
            else:
                x += 1
    return moves


def _without(edits, moves):
    """去掉已经算作移动的部分，剩下的仍按改动列出。"""
    def rest(start: int, end: int, gone: list[tuple[int, int]]) -> list[tuple[int, int]]:
        pieces = []
        for first, last in sorted(gone):
            if start <= first and last <= end:
                pieces.append((start, first))
                start = last
        pieces.append((start, end))
        return [piece for piece in pieces if piece[0] < piece[1]]

    for i1, i2, j1, j2 in edits:
        left = rest(i1, i2, [move[:2] for move in moves])
        right = rest(j1, j2, [move[2:] for move in moves])
        for index in range(max(len(left), len(right))):
            before = left[index] if index < len(left) else (i2, i2)
            after = right[index] if index < len(right) else (j2, j2)
            yield (*before, *after)


def _change(kind: str, old: _Side, new: _Side, before: tuple[int, int], after: tuple[int, int]) -> dict:
    sides = [_place(old, *before), _place(new, *after)]
    text = sides[0]["text"] + sides[1]["text"]
    in_table = [place.pop("table") for place in sides]
    return {
        "type": kind,
        "before": sides[0],
        "after": sides[1],
        "has_number": kind != "moved" and bool(_NUMBER.search(text)),
        # 扫描件的字是识别出来的，可能是识别错而不是真的改过。
        "scanned": any(place.pop("scanned") for place in sides),
        "in_table": in_table,
    }


def _place(side: _Side, start: int, end: int) -> dict:
    """一侧的文字、前后文和位置；这一侧没有内容时位置指向前一个词，text 为空。"""
    if start < end:
        spans = list(side.spans(start, end))
    else:
        word = side.words[min(max(start - 1, 0), len(side.words) - 1)]
        spans = [(word.block, word.start, word.end)]
    places = []
    for block, first, last in spans:
        source = side.blocks[block]
        place = {"page": source.page, "box": source.box}
        side.marks.append((place, QuoteBox(source.page, source.box, source.body[first:last],
                                           before=source.body[max(0, first - CONTEXT_CHARS):first])))
        places.append(place)
    if start < end and (side.same_block(start - 1, start) or side.same_block(end - 1, end)):
        side.loose.update(map(id, places))
    return {
        "text": side.text(start, end)[:MAX_TEXT_CHARS],
        "context_before": side.before(start),
        "context_after": side.after(end),
        "places": places,
        "scanned": start < end and any(side.blocks[block].scanned for block, _, _ in spans),
        "table": any(side.blocks[block].table for block, _, _ in spans),
    }


def _punctuation(matches, moves, old: _Side, new: _Side) -> list[dict]:
    """文字相同、只有标点不同的地方，移动过的段落里面也比。全角半角和空格不算。"""
    edits = _edits(matches, len(old.words), len(new.words))
    found: dict[tuple[int, int], dict] = {}

    def compare(i: int, j: int) -> None:
        if old.gap(i) != new.gap(j):
            found[j, i] = _punctuation_change(old, new, i, j)

    x = y = 0
    for i1, i2, j1, j2 in [*edits, (len(old.words), len(old.words), len(new.words), len(new.words))]:
        # 没变的一段：词和词之间逐处比；全文开头、结尾没有改动时，开头、结尾的标点也比。
        if x < i1:
            if x == 0 and y == 0:
                compare(-1, -1)
            for offset in range(i1 - x - 1):
                compare(x + offset, y + offset)
            if i1 == len(old.words) and j1 == len(new.words):
                compare(i1 - 1, j1 - 1)
        # 改动的两侧：替换时两头各比一次；增删时，原来那处标点应当还在增删内容的某一头。
        if i1 < i2 and j1 < j2:
            compare(i1 - 1, j1 - 1)
            compare(i2 - 1, j2 - 1)
        elif i1 < i2 and new.gap(j1 - 1) not in (old.gap(i1 - 1), old.gap(i2 - 1)):
            compare(i2 - 1, j1 - 1)
        elif j1 < j2 and old.gap(i1 - 1) not in (new.gap(j1 - 1), new.gap(j2 - 1)):
            compare(i1 - 1, j2 - 1)
        x, y = i2, j2
    for i1, i2, j1, _ in moves:
        for offset in range(i2 - i1 - 1):
            compare(i1 + offset, j1 + offset)
    return [found[key] for key in sorted(found)]


def _punctuation_change(old: _Side, new: _Side, i: int, j: int) -> dict:
    word, following = new.words[max(j, 0)], new.words[min(j + 1, len(new.words) - 1)]
    body = new.blocks[word.block].body
    return {
        "before": old.gap(i), "after": new.gap(j),
        "context_before": body[max(0, word.end - CONTEXT_CHARS):word.end].split("\n")[-1] if j >= 0 else "",
        "context_after": new.blocks[following.block].body[following.start:][:CONTEXT_CHARS].split("\n")[0]
        if j + 1 < len(new.words) else "",
        "before_page": old.blocks[old.words[max(i, 0)].block].page,
        "after_page": new.blocks[word.block].page,
    }
