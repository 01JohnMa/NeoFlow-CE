"""ParseResult 契约 - 解析后端与下游能力之间的统一块模型。

契约要点（#2 / #8）：
- 文档 → 页 → 块；块 type 原样存放 MinerU 传来的类型名，不翻译、不设白名单，
  坐标统一到页面像素空间；
- source 标记内容来源：native-text | ocr | vlm | office-xml；
- confidence 可为 null：
  * VLM 一律 null（VLM 没有校准过的块级置信度，禁止伪造）；
  * native-text / office-xml 固定 1.0；
  * ocr 透传模型 score，拿不到时保持 null。

MinerU 的 middle.json / content_list.json 只是 adapter 内部输入，
下游只依赖本契约。
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# 下游只需要下面几组语义判断，在这里统一定义；没有列出的类型（含今后新增的）
# 一律按正文处理。类型名与 MinerU 一致（image、chart、equation、page_number……）。
TITLE_BLOCK_TYPES = frozenset({"doc_title", "paragraph_title"})
# image / chart：chart 与 image 同构（body + caption/footnote），图内容未经解释，只保留占位与来源未知标记。
VISUAL_BLOCK_TYPES = frozenset({"image", "chart"})
# aside_text：上游按页边内容分组（与 header/footer/page_number 同组，默认渲染隐藏），按页脚语义保留可引用原文；
# 实测 8 块中仅 2 块是真实提示，其余为副本标记与印章边缘残渣。
FOOTER_BLOCK_TYPES = frozenset({"footer", "page_number", "aside_text"})
PAGE_DECORATION_BLOCK_TYPES = FOOTER_BLOCK_TYPES | {"header"}  # 页眉页脚类

SOURCE_TYPES = (
    "native-text",
    "ocr",
    "vlm",
    "office-xml",
    "unknown",
)

COORDINATE_SPACE_PIXEL = "pixel"
COORDINATE_SPACE_NORMALIZED = "normalized-1000"


def resolve_confidence(source: str, confidence: Optional[float]) -> Optional[float]:
    if source in ("vlm", "unknown"):
        return None
    if source in ("native-text", "office-xml"):
        return 1.0
    return confidence


@dataclass
class Block:

    id: str
    type: str
    bbox: List[float]
    reading_order: int
    text: Optional[str] = None
    table_html: Optional[str] = None
    image_path: Optional[str] = None
    latex: Optional[str] = None
    source: str = "ocr"
    confidence: Optional[float] = None

    def __post_init__(self):
        if not isinstance(self.type, str) or not self.type:
            raise ValueError(f"非法块类型: {self.type!r}")
        if self.source not in SOURCE_TYPES:
            raise ValueError(f"非法来源: {self.source}")
        self.confidence = resolve_confidence(self.source, self.confidence)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "bbox": self.bbox,
            "text": self.text,
            "table_html": self.table_html,
            "image_path": self.image_path,
            "latex": self.latex,
            "source": self.source,
            "confidence": self.confidence,
            "reading_order": self.reading_order,
        }


@dataclass
class Page:

    page_no: int
    width: float
    height: float
    blocks: List[Block] = field(default_factory=list)
    markdown: Optional[str] = None
    coordinate_space: str = COORDINATE_SPACE_PIXEL

    def to_dict(self) -> Dict[str, Any]:
        return {
            "page_no": self.page_no,
            "width": self.width,
            "height": self.height,
            "coordinate_space": self.coordinate_space,
            "markdown": self.markdown,
            "blocks": [block.to_dict() for block in self.blocks],
        }


@dataclass
class ParseResult:

    pages: List[Page] = field(default_factory=list)
    markdown: str = ""
    engine: Dict[str, Any] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pages": [page.to_dict() for page in self.pages],
            "markdown": self.markdown,
            "engine": self.engine,
            "warnings": self.warnings,
        }
