"""内置审核清单：config/review_library/*.json，一个文件一个场景，按文件名排序。"""

import json
from pathlib import Path
from typing import Any, Dict, List

from loguru import logger

from services.review_rules import normalize_review_rules

LIBRARY_DIR = Path(__file__).resolve().parents[1] / "config" / "review_library"


def load_entry(path: Path) -> Dict[str, Any]:
    """读一个清单文件；文件不合格时抛异常。id 没写时取文件名。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        "id": str(data.get("id") or path.stem),
        "name": data["name"],
        "description": data.get("description"),
        "rules": normalize_review_rules(data["rules"]),
    }


def load_library() -> List[Dict[str, Any]]:
    entries = []
    for path in sorted(LIBRARY_DIR.glob("*.json")):
        try:
            entries.append(load_entry(path))
        except Exception as exc:
            # 内置文件写坏由单元测试拦下；线上只少这一份，不让整个列表失败。
            logger.opt(exception=exc).error(f"审核清单文件读取失败: {path.name}")
    return entries
