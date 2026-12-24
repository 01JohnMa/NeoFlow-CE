"""verbatim 切片 - 按 Block.id 闭区间从 ParseResult 还原原文（ADR-0016）。

`x-neoflow-verbatim` 字段由模型返回 start/end block id，平台侧用本模块把
原文切出来：长文本保真从「模型生成」转为「结构化定位」。

文档顺序：页按 `page_no` 升序，页内块按 `reading_order` 升序；块以
`Block.id` 寻址。切片为闭区间 [start, end]（start == end 合法），各块的
文本贡献按文档顺序用 "\\n" 连接；允许跨页，页与页之间同样只用 "\\n"
（不引入分页符等额外标记）。image/equation 等无文本块的空贡献仍占位
（产生空行），用于标记无文本块在区间中的位置。

页眉页脚：type 为 header/footer/page_number/aside_text 的块默认在切片区间内跳过（不占位、
不贡献文本），避免跨页切片夹进「机密」「第 8 页 共 89 页」这类重复行；
`include_headers=True` 可显式打开（后续页眉页脚集中渲染可能复用），
打开后它们与普通块一样占位并贡献文本。

单块文本贡献：
- table 块：MinerU 把表格标题/脚注写进 `text`、表体放在 `table_html`
  （见 mineru_task_normalizer 的 `_content`），所以输出 = 标题行（text 若
  有）+ 换行 + 表体投影；text 为空的 table 块维持仅输出表体投影；
- 其余块 `text` 非空 → 原样返回，不做任何清洗（主保真路径）；
- `text` 空且 `table_html` 非空 → 用 stdlib 正则把 HTML 剥成纯文本
  （见 `_strip_table_html` 的保真度注意）；
- 其余（image/equation 等）→ 贡献空字符串，不报错。

失败语义（`VerbatimSliceError.reason`）：
- `unknown_block`：start/end 任一 block id 在文档中不存在；
- `bad_order`：start 在文档顺序上位于 end 之后；
- `empty_slice`：整段切完没有任何文本贡献（默认跳过的 header/footer
  不算贡献）。

本模块是纯函数：无 IO、无第三方依赖（HTML 剥离只用 re，不 import
bs4/lxml）。阶段 2c 之外的接入（extract_service / prompt）另行处理。
"""

import html
import re
from typing import Dict, List

from services.parse_result import PAGE_DECORATION_BLOCK_TYPES, Block, ParseResult

UNKNOWN_BLOCK = "unknown_block"
BAD_ORDER = "bad_order"
EMPTY_SLICE = "empty_slice"


class VerbatimSliceError(RuntimeError):
    """verbatim 切片失败；`reason` 为上面的机器可读原因码。"""

    def __init__(self, reason: str, message: str = ""):
        super().__init__(f"{reason}: {message}" if message else reason)
        self.reason = reason
        self.message = message


_TAG_RE = re.compile(r"<[^>]*>")
_HTML_MARKUP_RE = re.compile(
    r"</?(?:table|thead|tbody|tfoot|tr|td|th|caption|colgroup|col)(?=[\s/>])[^<>]*>"
    r"|</(?:b|i|u|s|em|strong|span|sup|sub|p|div|a|code|pre|small|mark)\s*>"
    r"|<(?:br|hr|img|wbr)(?=[\s/>])[^<>]*>",
    re.IGNORECASE,
)
_ROW_END_RE = re.compile(r"</tr\s*>", re.IGNORECASE)
_CELL_END_RE = re.compile(r"</t[dh]\s*>", re.IGNORECASE)
_SUPERSCRIPT_RE = re.compile(r"<sup\b[^>]*>(.*?)</sup\s*>", re.IGNORECASE)
_SUBSCRIPT_RE = re.compile(r"<sub\b[^>]*>(.*?)</sub\s*>", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")
# 行内空白：折叠空格但保留制表符（制表符是单元格分隔符，不能折叠掉）。
_INLINE_WHITESPACE_RE = re.compile(r"[^\S\t]+")
_TAB_PAD_RE = re.compile(r"[^\S\t]*\t[^\S\t]*")


def _strip_table_html(table_html: str) -> str:
    """把 table_html 剥成纯文本 - 行结构保留，列对齐/样式不追求还原。

    投影规则（取舍）：
    - 无明确 HTML 标记的历史 table_html 表体按原字符串返回；
    - </tr> → 换行：一行的单元格内容保持在同一行，表格里的编号列表
      因此保持逐行，不塌成一行；
    - </td> / </th> → 制表符：单元格分隔仍可辨认；
    - sup / sub → ^{内容} / _{内容}：保留上下标关系及分组；
    - 其余标签（含属性/自闭合）→ 单空格；
    - 实体按 HTML 规则一次解码（html.unescape，与 table_records 的
      HTMLParser 相同）：表体是转义过的 HTML（MinerU 把撇号写成 &#x27;），
      &amp;lt; 只解成 &lt;，不会再解成 <；
    - 行内多余空白折叠为单空格、制表符两侧空白并入制表符，去首尾空白，
      空行丢弃；折叠逐行进行，不跨行。

    这个投影的目标是「表格块也能对上可引用的原文」，而不是还原表格；
    原文保真的主路径始终是 text 块的原样输出。
    """
    if not _HTML_MARKUP_RE.search(table_html):
        return table_html
    text = _WHITESPACE_RE.sub(" ", table_html)
    text = _ROW_END_RE.sub("\n", text)
    text = _CELL_END_RE.sub("\t", text)
    text = _SUPERSCRIPT_RE.sub(r"^{\1}", text)
    text = _SUBSCRIPT_RE.sub(r"_{\1}", text)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = (
        _TAB_PAD_RE.sub(
            "\t", _INLINE_WHITESPACE_RE.sub(" ", line)
        ).strip()
        for line in text.split("\n")
    )
    return "\n".join(line for line in lines if line)


project_table_html = _strip_table_html


def _ordered_blocks(parse_result: ParseResult) -> List[Block]:
    blocks: List[Block] = []
    for page in sorted(parse_result.pages, key=lambda page: page.page_no):
        blocks.extend(sorted(page.blocks, key=lambda block: block.reading_order))
    return blocks


def _block_text(block: Block) -> str:
    if block.type == "table":
        caption = block.text or ""
        body = _strip_table_html(block.table_html) if block.table_html else ""
        if caption and body:
            return caption + "\n" + body
        return caption or body
    if block.text:
        return block.text
    if block.table_html:
        return _strip_table_html(block.table_html)
    return ""


_HEADER_FOOTER_TYPES = PAGE_DECORATION_BLOCK_TYPES


def slice_verbatim(
    parse_result: ParseResult,
    start_block_id: str,
    end_block_id: str,
    *,
    include_headers: bool = False,
) -> str:
    """按闭区间 [start_block_id, end_block_id] 切出 verbatim 原文。

    纯函数：只读 parse_result，不做任何 IO。失败抛 `VerbatimSliceError`
    （unknown_block / bad_order / empty_slice）。

    `include_headers=False`（默认）时，区间内的 header/footer 块整体
    跳过：不占位、不贡献文本，跨页切片不会夹进页眉页脚重复行；
    `True` 时它们与普通块一样占位并贡献文本（页眉页脚集中渲染复用）。
    header/footer 块的 id 仍可作为 start/end 锚点，只是默认不贡献。
    """
    blocks = _ordered_blocks(parse_result)
    positions: Dict[str, int] = {
        block.id: position for position, block in enumerate(blocks)
    }
    missing = [
        block_id
        for block_id in (start_block_id, end_block_id)
        if block_id not in positions
    ]
    if missing:
        raise VerbatimSliceError(UNKNOWN_BLOCK, ",".join(missing))
    start_position = positions[start_block_id]
    end_position = positions[end_block_id]
    if start_position > end_position:
        raise VerbatimSliceError(
            BAD_ORDER, f"{start_block_id} 在 {end_block_id} 之后"
        )
    contributions = [
        _block_text(block)
        for block in blocks[start_position : end_position + 1]
        if include_headers or block.type not in _HEADER_FOOTER_TYPES
    ]
    if not any(text.strip() for text in contributions):
        raise VerbatimSliceError(
            EMPTY_SLICE, f"{start_block_id}..{end_block_id}"
        )
    return "\n".join(contributions)
