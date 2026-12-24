"""NeoFlow v1 公共合同：线格式的唯一定义处，只有常量与纯函数。

这里回答"内部状态和记录对外长什么样"：problem 文档、各接口的响应 schema 与示例、任务状态与进度的
对外映射、时间格式与 7 天可查询期、Prefer/wait 与分页令牌的解析、任务与批次资源的组装。
值从哪来在 services/public_v1_read_model.py，传输在 api/routes/public_v1.py。
本模块不 import FastAPI，也不读存储。
"""

from __future__ import annotations

import base64
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from loguru import logger

from api.exceptions import ProblemError
from services.evidence import TASK_STATES
from services.public_v1_read_model import USAGE_FIELDS, normalize_usage, zero_usage

_PROBLEM_SCHEMA = {
    "type": "object",
    "properties": {
        "type": {"type": "string"},
        "title": {"type": "string"},
        "status": {"type": "integer"},
        "detail": {"type": "string"},
        "instance": {"type": "string"},
        "code": {"type": "string"},
        "errors": {"type": "object"},
    },
    "required": ["type", "title", "status", "detail", "code"],
}
_TIMESTAMP = {"type": "string", "format": "date-time"}
_NULLABLE_TIMESTAMP = {"type": ["string", "null"], "format": "date-time"}
_TASK_STATUS = {
    "type": "string",
    "enum": ["queued", "running", "succeeded", "failed", "canceled"],
    "description": "任务状态；succeeded、failed、canceled 为终态",
}


_USAGE_SCHEMA = {
    "type": "object",
    "description": "仅终态任务返回。抽取任务为本任务实际收到的模型响应用量；解析服务（MinerU）不报告 token，解析任务四个字段均为 0",
    "properties": {
        "input_tokens": {"type": "integer", "minimum": 0, "description": "模型输入 token 数"},
        "output_tokens": {"type": "integer", "minimum": 0, "description": "模型输出 token 数"},
        "total_tokens": {"type": "integer", "minimum": 0, "description": "输入与输出 token 总数"},
        "model_requests": {"type": "integer", "minimum": 0, "description": "实际收到模型响应的次数"},
    },
    "required": list(USAGE_FIELDS),
}


def _task_schema(**properties: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "type": "object",
        "required": ["id", "status", "progress", "stage", "created_at", "updated_at", "expires_at"],
        "properties": {
            "id": {"type": "string", "description": "任务 ID"},
            "status": _TASK_STATUS,
            "progress": {"type": "integer", "minimum": 0, "maximum": 100, "description": "进度百分比"},
            "stage": {"type": "string", "description": "执行阶段：queued、pending、parsing、llm、saving、completed、failed"},
            "created_at": {**_TIMESTAMP, "description": "受理时间"},
            "updated_at": {**_TIMESTAMP, "description": "最近更新时间"},
            "started_at": {**_NULLABLE_TIMESTAMP, "description": "开始执行时间；未开始为 null"},
            "finished_at": {**_NULLABLE_TIMESTAMP, "description": "结束时间；未结束为 null"},
            "expires_at": {**_TIMESTAMP, "description": "可查询截止时间，任务结束后保留 7 天"},
            "usage": _USAGE_SCHEMA,
            "error": {**_PROBLEM_SCHEMA, "description": "仅 failed、canceled 时出现；code 为 PARSE_FAILED 或 EXTRACT_FAILED"},
            **properties,
        },
    }


_PARSE_JOB_SCHEMA = _task_schema(
    document_id={"type": "string", "description": "本次解析的文档 ID"},
    page_count={"type": "integer", "description": "解析出的页数；成功后出现"},
)
_EVIDENCE_ENTRY_SCHEMA = {
    "type": "object",
    "required": ["state", "pages", "quotes"],
    "properties": {
        "state": {
            "type": "string",
            "enum": list(TASK_STATES),
            "description": "supported 找到了出处；no_support 原文没有该内容；unresolved 核对未通过，值没有进入 result",
        },
        "reason": {
            "type": ["string", "null"],
            "description": "响应始终带该字段。unresolved 的原因：insufficient 引文定位不到，ambiguous 原文有歧义，"
                           "conflict 原文互相矛盾，not_read 相关原文没读到（不等于原文没有）；其余为 null",
        },
        "pages": {"type": "array", "items": {"type": "integer", "minimum": 1}, "description": "证据所在页码，升序去重；没有证据时为空数组"},
        "quotes": {
            "type": "array",
            "description": "原文片段，每条对应一处证据引用；任务的解析结果读不到或响应超过网关上限时为空数组，页码仍见 pages",
            "items": {
                "type": "object",
                "required": ["page_no", "block_id", "text", "bbox"],
                "properties": {
                    "page_no": {"type": "integer", "minimum": 1, "description": "页号，从 1 开始"},
                    "block_id": {"type": "string", "description": "版面块 ID，与解析文本接口行首的块 ID 一致"},
                    "text": {"type": "string", "description": "原文片段；按整块引用时是该块的全文"},
                    "bbox": {
                        "type": ["array", "null"],
                        "items": {"type": "number", "minimum": 0, "maximum": 1},
                        "minItems": 4, "maxItems": 4,
                        "description": "片段所在版面块在页面上的位置 [x0, y0, x1, y1]，按页宽、页高的比例取 0–1，"
                                       "原点在左上角，与渲染尺寸无关。精度到版面块：短值落在长段落里时框住整段。"
                                       "页面没有版面坐标（如 Word 文档）时为 null",
                    },
                },
            },
        },
        "removed_members": {
            "type": "integer", "minimum": 1,
            "description": "仅数组字段出现：因核对未通过被移除、没有进入 result 的成员数",
        },
    },
}
_EXTRACT_JOB_SCHEMA = _task_schema(
    template_code={"type": "string", "description": "实际使用的模板编码；未传 template_code 时为自动登记的 AUTO_ 编码"},
    result={"type": ["object", "array", "null"], "description": "字段名到抽取值；成功后出现。整份文档的任务返回对象，逐页模板（per_page）返回数组，每页一项。原文没有依据的字段会省略，核对未通过的字段和数组成员同样省略，原因见 evidence"},
    evidence={
        "type": ["object", "null"],
        "description": "字段证据，成功后与 result 一起出现；请求传 cite_sources=false 或任务没有留存证据时为 null；"
                       "响应超过网关上限且清空原文片段后仍超限时也为 null。"
                       "键是相对 result 根的 JSON Pointer（RFC 6901），数组成员逐项给出，如 /requirements/3；"
                       "逐页任务带页序号，如 /0/name",
        "additionalProperties": _EVIDENCE_ENTRY_SCHEMA,
    },
)
_CONFIDENCE_SCHEMA = {
    "type": "string",
    "enum": ["high", "medium", "low"],
    "description": "模型自报的把握程度，没有校准过，不是概率",
}
_SORTED_CATEGORY_SCHEMA = {"type": ["string", "null"], "description": "类别名称，与规则里写的一致；没有归入任何类别时为 null"}
_SORTING_JOB_PROPERTIES = {
    "usage": {**_USAGE_SCHEMA, "description": "仅终态任务返回，为本任务实际收到的模型响应用量；解析不报告 token"},
    "document_id": {"type": "string", "description": "本次处理的文档 ID"},
    "template_code": {"type": "string", "description": "使用的模板编码；直接传 categories 时为空字符串"},
}
_CLASSIFY_JOB_SCHEMA = _task_schema(
    **_SORTING_JOB_PROPERTIES,
    error={**_PROBLEM_SCHEMA, "description": "仅 failed、canceled 时出现；code 为 CLASSIFY_FAILED"},
    result={
        "type": "object",
        "description": "分类结果，成功后出现",
        "required": ["category", "confidence", "reason", "source_pages", "pages_read", "page_count"],
        "properties": {
            "category": _SORTED_CATEGORY_SCHEMA,
            "confidence": _CONFIDENCE_SCHEMA,
            "reason": {"type": "string", "description": "判断理由"},
            "source_pages": {"type": "array", "items": {"type": "integer", "minimum": 1}, "description": "依据页，页号从 1 开始"},
            "pages_read": {"type": "integer", "minimum": 0, "description": "实际读了前几页"},
            "page_count": {"type": "integer", "minimum": 0, "description": "文档总页数"},
        },
    },
)
_SPLIT_JOB_SCHEMA = _task_schema(
    **_SORTING_JOB_PROPERTIES,
    error={**_PROBLEM_SCHEMA, "description": "仅 failed、canceled 时出现；code 为 SPLIT_FAILED"},
    result={
        "type": "object",
        "description": "拆分结果，成功后出现",
        "required": ["page_count", "segments", "omitted_pages"],
        "properties": {
            "page_count": {"type": "integer", "minimum": 0, "description": "文档总页数"},
            "segments": {
                "type": "array",
                "description": "按页序排列的段，每段是一份连续页组成的文档",
                "items": {
                    "type": "object",
                    "required": ["category", "start_page", "end_page", "confidence"],
                    "properties": {
                        "category": _SORTED_CATEGORY_SCHEMA,
                        "start_page": {"type": "integer", "minimum": 1, "description": "起始页号，从 1 开始"},
                        "end_page": {"type": "integer", "minimum": 1, "description": "结束页号，含本页"},
                        "confidence": {**_CONFIDENCE_SCHEMA, "description": "段内各页里最低的一档；模型自报，没有校准过"},
                    },
                },
            },
            "omitted_pages": {
                "type": "array", "items": {"type": "integer", "minimum": 1},
                "description": "allow_uncategorized=omit 时没有返回的页号；其余情况为空数组",
            },
        },
    },
)
_REVIEW_EVIDENCE_SCHEMA = {
    "type": "object",
    "required": ["document_id", "page", "quote", "box"],
    "properties": {
        "document_id": {"type": "string", "description": "证据所在文档的 ID"},
        "page": {"type": "integer", "minimum": 1, "description": "页号，从 1 开始"},
        "quote": {"type": "string", "description": "原文片段"},
        "box": {
            "type": ["array", "null"], "items": {"type": "number", "minimum": 0, "maximum": 1},
            "minItems": 4, "maxItems": 4,
            "description": "片段在页面上的位置 [x0, y0, x1, y1]，按页宽、页高的比例取 0–1，原点在左上角；定位不到时为 null",
        },
    },
}
_REVIEW_CHECK_SCHEMA = {
    "type": "object",
    "required": ["name", "requirement", "severity", "status", "confidence", "conclusion", "evidence", "issues", "calculations"],
    "properties": {
        "name": {"type": "string", "description": "审核点名称，与规则里写的一致"},
        "requirement": {"type": ["string", "null"], "description": "审核要求；为 null 时名称即要求"},
        "severity": {"type": "string", "enum": ["high", "medium", "low"], "description": "规则里给的严重程度"},
        "status": {
            "type": "string", "enum": ["pass", "fail", "not_found", "not_applicable", "undetermined"],
            "description": "pass 符合、fail 不符合、not_found 没提到、not_applicable 不适用、undetermined 无法判断",
        },
        "confidence": _CONFIDENCE_SCHEMA,
        "conclusion": {"type": "string", "description": "一句话结论"},
        "evidence": {
            "type": "array", "items": _REVIEW_EVIDENCE_SCHEMA,
            "description": "结论依据的原文，引文已逐字核对。pass 却为空，表示要求的是没有某种内容，通读后确实没有；fail 的依据写在 issues 里，这里为空",
        },
        "issues": {
            "type": "array", "description": "不符合或没提到的地方，一处一项；pass 时为空",
            "items": {
                "type": "object",
                "required": ["description", "suggestion", "evidence"],
                "properties": {
                    "description": {"type": "string"},
                    "suggestion": {"type": ["string", "null"], "description": "修改建议"},
                    "evidence": {"type": "array", "items": _REVIEW_EVIDENCE_SCHEMA},
                },
            },
        },
        "calculations": {
            "type": "array", "description": "用到的算式，由程序核算",
            "items": {
                "type": "object",
                "required": ["about", "left", "op", "right", "holds"],
                "properties": {
                    "about": {"type": ["string", "null"], "description": "在算什么，例如“第 2 行金额”"},
                    "left": {"type": "string"},
                    "op": {"type": "string", "enum": ["=", "!=", "<", "<=", ">", ">="]},
                    "right": {"type": "string"},
                    "holds": {"type": "boolean", "description": "程序核算是否成立"},
                },
            },
        },
    },
}
_REVIEW_JOB_PROPERTIES = {
    "usage": _SORTING_JOB_PROPERTIES["usage"],
    "document_ids": {"type": "array", "items": {"type": "string"}, "description": "本次审核的文档 ID，按提交顺序"},
    "template_code": {"type": "string", "description": "使用的模板编码；直接传 checks 时为空字符串"},
}
_REVIEW_JOB_SCHEMA = _task_schema(
    **_REVIEW_JOB_PROPERTIES,
    error={**_PROBLEM_SCHEMA, "description": "仅 failed、canceled 时出现；code 为 REVIEW_FAILED"},
    result={
        "type": "object",
        "description": "审核结果，成功后出现",
        "required": ["documents", "summary", "checks"],
        "properties": {
            "documents": {
                "type": "array", "description": "参与审核的文档",
                "items": {
                    "type": "object",
                    "required": ["document_id", "name", "label", "page_count", "unread_pages"],
                    "properties": {
                        "document_id": {"type": "string"},
                        "name": {"type": "string"},
                        "label": {"type": ["string", "null"], "description": "提交时给的文档标签"},
                        "page_count": {"type": "integer", "minimum": 0},
                        "unread_pages": {"type": "array", "items": {"type": "integer", "minimum": 1},
                                         "description": "没有读出文字的页；涉及这些页的内容需要人工看"},
                    },
                },
            },
            "summary": {
                "type": "object", "description": "各结论的审核点数量",
                "required": ["pass", "fail", "not_found", "not_applicable", "undetermined"],
                "properties": {
                    key: {"type": "integer", "minimum": 0}
                    for key in ("pass", "fail", "not_found", "not_applicable", "undetermined")
                },
            },
            "checks": {"type": "array", "items": _REVIEW_CHECK_SCHEMA, "description": "按规则里的顺序排列"},
        },
    },
)
_COMPARE_PLACE_SCHEMA = {
    "type": "object",
    "required": ["text", "context_before", "context_after", "places"],
    "properties": {
        "text": {"type": "string", "description": "这一侧的原文（按解析结果，表格单元格之间是制表符，最长 2000 字）；这一侧没有内容时为空字符串"},
        "context_before": {"type": "string", "description": "紧挨着前面的原文"},
        "context_after": {"type": "string", "description": "紧挨着后面的原文"},
        "places": {
            "type": "array", "description": "在页面上的位置；新增、删除时没有内容的一侧给出它本应在的一处",
            "items": {
                "type": "object", "required": ["page", "box"],
                "properties": {
                    "page": {"type": "integer", "minimum": 1, "description": "页号，从 1 开始"},
                    "box": {
                        "type": ["array", "null"], "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
                        "description": "[x0, y0, x1, y1]，页面宽高的比例，左上角为原点；定位不到时为 null",
                    },
                },
            },
        },
    },
}
_COMPARE_JOB_SCHEMA = _task_schema(
    usage=_SORTING_JOB_PROPERTIES["usage"],
    document_ids={"type": "array", "items": {"type": "string"}, "description": "两份文档的 ID：原来的、新的"},
    error={**_PROBLEM_SCHEMA, "description": "仅 failed、canceled 时出现；code 为 COMPARE_FAILED"},
    result={
        "type": "object",
        "description": "比对结果，成功后出现",
        "required": ["documents", "summary", "changes", "punctuation"],
        "properties": {
            "documents": {
                "type": "array", "description": "两份文档：原来的、新的", "minItems": 2, "maxItems": 2,
                "items": {
                    "type": "object", "required": ["document_id", "name", "page_count", "unread_pages"],
                    "properties": {
                        "document_id": {"type": "string"},
                        "name": {"type": "string"},
                        "page_count": {"type": "integer", "minimum": 0},
                        "unread_pages": {"type": "array", "items": {"type": "integer", "minimum": 1},
                                         "description": "没有读出文字的页，没有参与比对；需要人工看"},
                    },
                },
            },
            "summary": {
                "type": "object", "description": "各类改动的处数",
                "required": ["changed", "added", "removed", "moved", "punctuation"],
                "properties": {
                    key: {"type": "integer", "minimum": 0}
                    for key in ("changed", "added", "removed", "moved", "punctuation")
                },
            },
            "changes": {
                "type": "array", "description": "内容改动，按文档里的先后排列",
                "items": {
                    "type": "object",
                    "required": ["type", "before", "after", "has_number", "scanned"],
                    "properties": {
                        "type": {"type": "string", "enum": ["changed", "added", "removed", "moved"]},
                        "before": _COMPARE_PLACE_SCHEMA,
                        "after": _COMPARE_PLACE_SCHEMA,
                        "has_number": {"type": "boolean", "description": "改动涉及数字"},
                        "scanned": {"type": "boolean", "description": "改动来自扫描件，可能是识别误差"},
                    },
                },
            },
            "punctuation": {
                "type": "array", "description": "文字相同、只有标点不同的地方",
                "items": {
                    "type": "object",
                    "required": ["before", "after", "context_before", "context_after", "before_page", "after_page"],
                    "properties": {
                        "before": {"type": "string", "description": "原来的标点"},
                        "after": {"type": "string", "description": "新的标点"},
                        "context_before": {"type": "string"},
                        "context_after": {"type": "string"},
                        "before_page": {"type": "integer", "minimum": 1},
                        "after_page": {"type": "integer", "minimum": 1},
                    },
                },
            },
        },
    },
)
_BATCH_SCHEMA = {
    "type": "object",
    "required": ["id", "status", "progress", "stage", "created_at", "updated_at", "expires_at", "counts", "items"],
    "properties": {
        "id": {"type": "string", "description": "批次 ID"},
        "status": {
            "type": "string",
            "enum": ["running", "succeeded", "failed"],
            "description": "批次状态；succeeded 表示所有条目都已结束，其中可能有失败条目",
        },
        "progress": {"type": "integer", "minimum": 0, "maximum": 100, "description": "全部结束为 100，否则为 0"},
        "stage": {"type": "string", "description": "第一个条目的执行阶段"},
        "created_at": _TIMESTAMP,
        "updated_at": _TIMESTAMP,
        "expires_at": {**_TIMESTAMP, "description": "可查询截止时间"},
        "usage": {
            "type": "object",
            "description": "仅终态批次返回；解析服务（MinerU）不报告 token，四个字段均为 0",
            "properties": {
                "input_tokens": {"type": "integer", "minimum": 0, "description": "模型输入 token 数"},
                "output_tokens": {"type": "integer", "minimum": 0, "description": "模型输出 token 数"},
                "total_tokens": {"type": "integer", "minimum": 0, "description": "输入与输出 token 总数"},
                "model_requests": {"type": "integer", "minimum": 0, "description": "实际收到模型响应的次数"},
            },
            "required": list(USAGE_FIELDS),
        },
        "counts": {
            "type": "object",
            "description": "条目计数",
            "properties": {
                "total": {"type": "integer"},
                "succeeded": {"type": "integer"},
                "failed": {"type": "integer", "description": "失败或取消的条目数"},
            },
        },
        "items": {
            "type": "array",
            "description": "每个文件一个条目，顺序与提交顺序一致",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer", "description": "提交顺序，从 0 开始"},
                    "file_name": {"type": "string"},
                    "document_id": {"type": ["string", "null"]},
                    "job_id": {"type": ["string", "null"], "description": "该文件的解析任务 ID，可用解析任务接口取结果"},
                    "status": _TASK_STATUS,
                    "error": {**_PROBLEM_SCHEMA, "type": ["object", "null"], "description": "失败时为 PARSE_FAILED 问题详情，否则为 null"},
                },
            },
        },
        "error": {"type": "null"},
    },
}
_PAGE_TOKEN_SCHEMA = {"type": "string", "description": "还有后续页时出现，作为下一次请求的 page_token"}
_PARSE_RESULT_SCHEMA = {
    "type": "object",
    "required": ["page_count", "pages"],
    "properties": {
        "page_count": {"type": "integer", "description": "文档总页数"},
        "pages": {
            "type": "array",
            "description": "本次返回的页",
            "items": {
                "type": "object",
                "properties": {
                    "page_no": {"type": "integer", "description": "页号，从 1 开始"},
                    "width": {"type": "number"},
                    "height": {"type": "number"},
                    "coordinate_space": {"type": "string", "description": "bbox 的坐标空间：pixel、normalized-1000 或 unavailable"},
                    "markdown": {"type": ["string", "null"], "description": "整页 Markdown；MinerU 解析结果为 null，文字在 blocks 里"},
                    "blocks": {
                        "type": "array",
                        "description": "版面块；reading_order 为阅读顺序",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "type": {"type": "string", "description": "块类型，沿用 MinerU 类型名，如 doc_title、text、table"},
                                "bbox": {"type": ["array", "null"], "items": {"type": "number"}},
                                "text": {"type": ["string", "null"]},
                                "table_html": {"type": ["string", "null"]},
                                "image_path": {"type": ["string", "null"]},
                                "latex": {"type": ["string", "null"]},
                                "source": {"type": "string", "description": "内容来源：native-text、ocr、vlm 或 office-xml"},
                                "confidence": {"type": ["number", "null"]},
                                "reading_order": {"type": ["integer", "null"]},
                            },
                        },
                    },
                },
            },
        },
        "next_page_token": _PAGE_TOKEN_SCHEMA,
    },
}
_PARSE_TEXT_SCHEMA = {
    "type": "object",
    "required": ["page_count", "pages"],
    "properties": {
        "page_count": {"type": "integer", "description": "文档总页数"},
        "pages": {
            "type": "array",
            "description": "本次返回的页",
            "items": {
                "type": "object",
                "properties": {
                    "page": {"type": "integer", "description": "页号，从 1 开始"},
                    "text": {"type": "string", "description": "每个版面块一行（表格占多行），行首是块 ID；页眉、页脚、页码已去掉"},
                },
            },
        },
        "next_page_token": _PAGE_TOKEN_SCHEMA,
    },
}

_EXAMPLE_JOB_ID = "6f1c2a9e-8b3d-4c5e-9f10-2a3b4c5d6e7f"
_EXAMPLE_DOCUMENT_ID = "0b7e4d21-5c3a-4f8e-a9d6-1e2f3a4b5c6d"
_EXAMPLE_QUEUED = {
    "id": _EXAMPLE_JOB_ID,
    "status": "queued",
    "progress": 0,
    "stage": "queued",
    "created_at": "2026-11-24T10:00:00Z",
    "updated_at": "2026-11-24T10:00:00Z",
    "started_at": None,
    "finished_at": None,
    "expires_at": "2026-12-01T10:00:00Z",
}
_EXAMPLE_SUCCEEDED = {
    **_EXAMPLE_QUEUED,
    "status": "succeeded",
    "progress": 100,
    "stage": "completed",
    "updated_at": "2026-11-24T10:00:18Z",
    "started_at": "2026-11-24T10:00:01Z",
    "finished_at": "2026-11-24T10:00:18Z",
    "expires_at": "2026-12-01T10:00:18Z",
    "usage": {"input_tokens": 1006, "output_tokens": 24, "total_tokens": 1030, "model_requests": 1},
}
_EXAMPLE_PARSE_QUEUED = {**_EXAMPLE_QUEUED, "document_id": _EXAMPLE_DOCUMENT_ID}
_EXAMPLE_PARSE_SUCCEEDED = {**_EXAMPLE_SUCCEEDED, "document_id": _EXAMPLE_DOCUMENT_ID, "page_count": 12,
                            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "model_requests": 0}}
_EXAMPLE_EXTRACT_QUEUED = {**_EXAMPLE_QUEUED, "template_code": "PRJ_BASIC_INFO"}
_EXAMPLE_EXTRACT_SUCCEEDED = {
    **_EXAMPLE_SUCCEEDED,
    "template_code": "PRJ_BASIC_INFO",
    "result": {"项目名称": "一项评价 XX 片治疗原发性高血压的 III 期临床试验", "申办方": "某某制药有限公司",
               "特殊要求": ["【入选】年龄 18 周岁以上"]},
    "evidence": {
        "/项目名称": {"state": "supported", "reason": None, "pages": [1],
                   "quotes": [{"page_no": 1, "block_id": "p1-b2", "text": "一项评价 XX 片治疗原发性高血压的 III 期临床试验",
                               "bbox": [0.12, 0.08, 0.88, 0.12]}]},
        "/申办方": {"state": "supported", "reason": None, "pages": [1],
                  "quotes": [{"page_no": 1, "block_id": "p1-b3", "text": "申办方：某某制药有限公司", "bbox": [0.12, 0.15, 0.6, 0.18]}]},
        "/特殊要求/0": {"state": "supported", "reason": None, "pages": [5],
                      "quotes": [{"page_no": 5, "block_id": "p5-b9", "text": "年龄 18 周岁以上", "bbox": [0.1, 0.42, 0.9, 0.47]}]},
        "/适应症": {"state": "no_support", "reason": None, "pages": [], "quotes": []},
        "/特殊要求": {"state": "unresolved", "reason": "insufficient", "pages": [], "quotes": [], "removed_members": 2},
    },
}


_EXAMPLE_SORTING_QUEUED = {**_EXAMPLE_QUEUED, "document_id": _EXAMPLE_DOCUMENT_ID, "template_code": ""}
_EXAMPLE_CLASSIFY_SUCCEEDED = {
    **_EXAMPLE_SUCCEEDED,
    "document_id": _EXAMPLE_DOCUMENT_ID,
    "template_code": "",
    "result": {"category": "发票", "confidence": "high", "reason": "首页标题为增值税发票，列有价税合计",
               "source_pages": [1], "pages_read": 2, "page_count": 2},
}
_EXAMPLE_SPLIT_SUCCEEDED = {
    **_EXAMPLE_SUCCEEDED,
    "document_id": _EXAMPLE_DOCUMENT_ID,
    "template_code": "",
    "result": {
        "page_count": 5,
        "segments": [
            {"category": "发票", "start_page": 1, "end_page": 1, "confidence": "high"},
            {"category": "发票", "start_page": 2, "end_page": 2, "confidence": "high"},
            {"category": "合同", "start_page": 3, "end_page": 5, "confidence": "medium"},
        ],
        "omitted_pages": [],
    },
}


_EXAMPLE_REVIEW_DOCUMENTS = [_EXAMPLE_DOCUMENT_ID, "3c4d5e6f-7a8b-4c9d-8e0f-1a2b3c4d5e6f"]
_EXAMPLE_REVIEW_QUEUED = {**_EXAMPLE_QUEUED, "document_ids": _EXAMPLE_REVIEW_DOCUMENTS, "template_code": ""}
_EXAMPLE_REVIEW_SUCCEEDED = {
    **_EXAMPLE_SUCCEEDED,
    "document_ids": _EXAMPLE_REVIEW_DOCUMENTS,
    "template_code": "",
    "result": {
        "documents": [
            {"document_id": _EXAMPLE_REVIEW_DOCUMENTS[0], "name": "采购订单.pdf", "label": "采购订单", "page_count": 1, "unread_pages": []},
            {"document_id": _EXAMPLE_REVIEW_DOCUMENTS[1], "name": "发票.pdf", "label": "发票", "page_count": 1, "unread_pages": []},
        ],
        "summary": {"pass": 0, "fail": 1, "not_found": 0, "not_applicable": 0, "undetermined": 0},
        "checks": [{
            "name": "金额一致", "requirement": "发票金额不得超过订单金额", "severity": "high",
            "status": "fail", "confidence": "high", "conclusion": "发票金额高于订单金额",
            "evidence": [],
            "issues": [{
                "description": "订单 1000 元，发票 1200 元", "suggestion": "请供应商重开发票",
                "evidence": [{"document_id": _EXAMPLE_REVIEW_DOCUMENTS[1], "page": 1,
                              "quote": "价税合计 1200.00", "box": [0.1, 0.62, 0.55, 0.66]}],
            }],
            "calculations": [{"about": "发票金额与订单金额", "left": "1200.00", "op": "<=", "right": "1000.00", "holds": False}],
        }],
    },
}


_EXAMPLE_COMPARE_QUEUED = {**_EXAMPLE_QUEUED, "document_ids": _EXAMPLE_REVIEW_DOCUMENTS}
_EXAMPLE_COMPARE_SUCCEEDED = {
    **_EXAMPLE_SUCCEEDED,
    "document_ids": _EXAMPLE_REVIEW_DOCUMENTS,
    "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "model_requests": 0},
    "result": {
        "documents": [
            {"document_id": _EXAMPLE_REVIEW_DOCUMENTS[0], "name": "合同初稿.docx", "page_count": 3, "unread_pages": []},
            {"document_id": _EXAMPLE_REVIEW_DOCUMENTS[1], "name": "合同回传稿.pdf", "page_count": 3, "unread_pages": []},
        ],
        "summary": {"changed": 1, "added": 0, "removed": 0, "moved": 0, "punctuation": 0},
        "changes": [{
            "type": "changed",
            "before": {"text": "30", "context_before": "甲方应在收到发票后 ", "context_after": " 日内付款。",
                       "places": [{"page": 2, "box": [0.1, 0.31, 0.9, 0.34]}]},
            "after": {"text": "60", "context_before": "甲方应在收到发票后 ", "context_after": " 日内付款。",
                      "places": [{"page": 2, "box": [0.1, 0.33, 0.9, 0.36]}]},
            "has_number": True,
            "scanned": False,
        }],
        "punctuation": [],
    },
}


def _example_batch(status: str) -> Dict[str, Any]:
    done = status == "succeeded"
    item_status = "succeeded" if done else "queued"
    result = {
        "id": "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d",
        "status": status,
        "progress": 100 if done else 0,
        "stage": "completed" if done else "queued",
        "created_at": "2026-11-24T10:00:00Z",
        "updated_at": "2026-11-24T10:00:00Z",
        "expires_at": "2026-12-01T10:00:00Z",
        "counts": {"total": 2, "succeeded": 2 if done else 0, "failed": 0},
        "items": [
            {"index": index, "file_name": name, "document_id": document_id, "job_id": job_id, "status": item_status, "error": None}
            for index, (name, document_id, job_id) in enumerate([
                ("方案.pdf", _EXAMPLE_DOCUMENT_ID, _EXAMPLE_JOB_ID),
                ("知情同意书.pdf", "3c4d5e6f-7a8b-4c9d-8e0f-1a2b3c4d5e6f", "7d8e9f0a-1b2c-4d3e-9f4a-5b6c7d8e9f0a"),
            ])
        ],
        "error": None,
    }
    if done:
        result["usage"] = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "model_requests": 0}
    return result


_EXAMPLE_PARSE_RESULT = {
    "page_count": 12,
    "pages": [
        {
            "page_no": 1,
            "width": 1191,
            "height": 1684,
            "coordinate_space": "pixel",
            "markdown": "# 临床试验方案\n\n方案编号：XX-2026-001",
            "blocks": [
                {
                    "id": "p1-b1",
                    "type": "doc_title",
                    "bbox": [120, 180, 1070, 240],
                    "text": "临床试验方案",
                    "table_html": None,
                    "image_path": None,
                    "latex": None,
                    "source": "native-text",
                    "confidence": 1.0,
                    "reading_order": 1,
                }
            ],
        }
    ],
    "next_page_token": "MTA",
}
_EXAMPLE_PARSE_TEXT = {
    "page_count": 12,
    "pages": [{"page": 1, "text": "[p1-b1] 临床试验方案\n[p1-b2] 方案编号：XX-2026-001"}],
    "next_page_token": "MTA",
}


def _json(description: str, schema: Dict[str, Any], example: Dict[str, Any]) -> Dict[str, Any]:
    return {"description": description, "content": {"application/json": {"schema": schema, "example": example}}}


def _problem_response(description: str, *, retry_after: bool = False) -> Dict[str, Any]:
    response: Dict[str, Any] = {"description": description, "content": {"application/problem+json": {"schema": _PROBLEM_SCHEMA}}}
    if retry_after:
        response["headers"] = {"Retry-After": {"description": "建议的重试间隔秒数", "schema": {"type": "string"}}}
    return response


_COMMON_ERRORS = {
    401: _problem_response("缺少或无效的调用身份"),
    403: _problem_response("调用方没有该能力的权限，或请求没有有效的租户范围"),
    429: _problem_response("请求过于频繁，按 Retry-After 稍后重试", retry_after=True),
    500: _problem_response("未预期的内部错误，错误码 INTERNAL_ERROR"),
    503: _problem_response("服务暂时不可用，按 Retry-After 稍后重试", retry_after=True),
}
_SUBMISSION_ERRORS = {
    400: _problem_response("multipart 请求体无法解析，错误码 INVALID_INPUT"),
    413: _problem_response("文件超过大小上限（单个文件 20 MB，合并后 50 MB），错误码 FILE_TOO_LARGE"),
    415: _problem_response("请求不是 multipart/form-data，错误码 UNSUPPORTED_MEDIA_TYPE"),
}
_IDEMPOTENCY_IN_USE = "同一幂等键的请求仍在受理，错误码 IDEMPOTENCY_KEY_IN_USE"
_INVALID_SUBMISSION = "参数无效，错误码 INVALID_INPUT；同一幂等键配了不同请求内容，错误码 IDEMPOTENCY_KEY_REUSED"
_TASK_NOT_FOUND = _problem_response("任务不存在或已过期，错误码 JOB_NOT_FOUND、JOB_EXPIRED")
_INVALID_QUERY = _problem_response("请求参数无效，错误码 INVALID_INPUT")
_RESULT_ERRORS = {
    404: _TASK_NOT_FOUND,
    409: _problem_response("任务尚未成功，错误码 JOB_NOT_SUCCEEDED"),
    413: _problem_response("单页结果超过网关 2 MB 响应上限，错误码 FILE_TOO_LARGE"),
}

PREFER_SUBMIT = (
    "可选，RFC 7240 偏好。`wait=N` 最多等待 N 秒（上限 20 秒）：窗口内完成返回 200 和终态资源，"
    "否则返回 202。不带此头立即返回 202。"
)
PREFER_QUERY = "可选，`wait=N` 表示任务未结束时最多等待 N 秒（上限 20 秒）再返回。"
IDEMPOTENCY_KEY = (
    "可选，幂等键。用同一个键重放相同请求返回原任务；同一个键配不同请求内容返回 422 IDEMPOTENCY_KEY_REUSED，"
    "前一个同键请求仍在受理时返回 409 IDEMPOTENCY_KEY_IN_USE。"
)
FILE_URLS = "文件下载链接（http/https），可传多个；链接主机须在部署允许名单内，内网、回环和云元数据地址会被拒绝。"
PARSE_MODE = "解析模式：pipeline（默认）或 vlm。"
LANGUAGE = "OCR 语言包代码，如 ch、en、japan、korean、chinese_cht；不传用解析服务默认值。"
ENABLE_FORMULA = "是否识别公式；不传用解析服务默认值。"
ENABLE_TABLE = "是否识别表格；不传用解析服务默认值。"
REMOVE_WATERMARK = "是否去除水印；不传用解析服务默认值。"
WATERMARK_KEYWORDS = "要去除的水印关键词，英文逗号分隔，最多 20 个。"
TARGET_PAGES = "只解析指定页，页号从 1 开始，如 1,3,5-10；不传解析全部页，最多 500 页。"
PAGE_SIZE = "每次返回的页数，默认 10，最大 50；结果过大时本次会少返回几页。"
PAGE_TOKEN = "分页令牌，传上一次响应里的 next_page_token；不传从第 1 页开始。"

# 各公开操作的 responses，与冻结的 openapi.json 逐项对应；改这里要重新导出 openapi.json。
CREATE_PARSE_JOB_RESPONSES = {
    200: _json("等待窗口内已结束，返回终态任务", _PARSE_JOB_SCHEMA, _EXAMPLE_PARSE_SUCCEEDED),
    202: _json("已受理，按 Location 查询任务", _PARSE_JOB_SCHEMA, _EXAMPLE_PARSE_QUEUED),
    **_SUBMISSION_ERRORS,
    409: _problem_response(_IDEMPOTENCY_IN_USE),
    422: _problem_response(_INVALID_SUBMISSION),
    **_COMMON_ERRORS,
}
GET_PARSE_JOB_RESPONSES = {200: _json("当前任务资源", _PARSE_JOB_SCHEMA, _EXAMPLE_PARSE_SUCCEEDED), 404: _TASK_NOT_FOUND, 422: _INVALID_QUERY, **_COMMON_ERRORS}
GET_PARSE_JOB_RESULT_RESPONSES = {
    200: _json("本批页面", _PARSE_RESULT_SCHEMA, _EXAMPLE_PARSE_RESULT),
    **_RESULT_ERRORS,
    422: _problem_response("page_token 无效，错误码 INVALID_INPUT"),
    **_COMMON_ERRORS,
}
GET_PARSE_JOB_TEXT_RESPONSES = {
    200: _json("本批页面文本", _PARSE_TEXT_SCHEMA, _EXAMPLE_PARSE_TEXT),
    **_RESULT_ERRORS,
    422: _problem_response("pages 或 page_token 无效，错误码 INVALID_INPUT"),
    **_COMMON_ERRORS,
}
CREATE_PARSE_BATCH_RESPONSES = {
    200: _json("等待窗口内全部结束，返回批次资源", _BATCH_SCHEMA, _example_batch("succeeded")),
    202: _json("已受理，按 Location 查询批次", _BATCH_SCHEMA, _example_batch("running")),
    **_SUBMISSION_ERRORS,
    404: _problem_response("document_ids 里有文档不存在或无权访问，错误码 JOB_NOT_FOUND"),
    409: _problem_response("同一幂等键的请求仍在受理（IDEMPOTENCY_KEY_IN_USE）；这些文档已有进行中的解析任务（JOB_IN_PROGRESS）"),
    422: _problem_response(_INVALID_SUBMISSION),
    **_COMMON_ERRORS,
}
GET_PARSE_BATCH_RESPONSES = {
    200: _json("当前批次资源", _BATCH_SCHEMA, _example_batch("succeeded")),
    404: _problem_response("批次不存在，错误码 JOB_NOT_FOUND"),
    422: _INVALID_QUERY,
    **_COMMON_ERRORS,
}
CREATE_EXTRACT_JOB_RESPONSES = {
    200: _json("等待窗口内已结束，返回终态任务", _EXTRACT_JOB_SCHEMA, _EXAMPLE_EXTRACT_SUCCEEDED),
    202: _json("已受理，按 Location 查询任务", _EXTRACT_JOB_SCHEMA, _EXAMPLE_EXTRACT_QUEUED),
    **_SUBMISSION_ERRORS,
    409: _problem_response(
        "同一幂等键的请求仍在受理（IDEMPOTENCY_KEY_IN_USE）；模板编码被未发布或非抽取配置占用（TEMPLATE_CONFLICT）；"
        "同一文件的抽取任务还没结束（JOB_IN_PROGRESS）"
    ),
    422: _problem_response(
        "参数无效，如缺少文档或字段、同时提交 fields 和 data_schema、声明无效、模板未开启按次覆盖，错误码 INVALID_INPUT；"
        "同一幂等键配了不同请求内容，错误码 IDEMPOTENCY_KEY_REUSED"
    ),
    **_COMMON_ERRORS,
}
GET_EXTRACT_JOB_RESPONSES = {200: _json("当前任务资源", _EXTRACT_JOB_SCHEMA, _EXAMPLE_EXTRACT_SUCCEEDED), 404: _TASK_NOT_FOUND, 422: _INVALID_QUERY, **_COMMON_ERRORS}



def _create_sorting_responses(
    schema: Dict[str, Any], succeeded: Dict[str, Any], *,
    queued: Dict[str, Any] = _EXAMPLE_SORTING_QUEUED, document_field: str = "document_id",
) -> Dict[int, Any]:
    return {
        200: _json("等待窗口内已结束，返回终态任务", schema, succeeded),
        202: _json("已受理，按 Location 查询任务", schema, queued),
        **_SUBMISSION_ERRORS,
        404: _problem_response(f"模板不存在（TEMPLATE_NOT_FOUND）；{document_field} 指向的文档不存在或无权访问（JOB_NOT_FOUND）"),
        409: _problem_response(_IDEMPOTENCY_IN_USE),
        422: _problem_response(_INVALID_SUBMISSION),
        **_COMMON_ERRORS,
        503: _problem_response(
            "服务暂时不可用，按 Retry-After 稍后重试；平台 Relay 模式下不提供本能力，错误码 CAPABILITY_UNAVAILABLE",
            retry_after=True,
        ),
    }


def _get_sorting_responses(schema: Dict[str, Any], succeeded: Dict[str, Any]) -> Dict[int, Any]:
    return {200: _json("当前任务资源", schema, succeeded), 404: _TASK_NOT_FOUND, 422: _INVALID_QUERY, **_COMMON_ERRORS}


CREATE_CLASSIFY_JOB_RESPONSES = _create_sorting_responses(_CLASSIFY_JOB_SCHEMA, _EXAMPLE_CLASSIFY_SUCCEEDED)
GET_CLASSIFY_JOB_RESPONSES = _get_sorting_responses(_CLASSIFY_JOB_SCHEMA, _EXAMPLE_CLASSIFY_SUCCEEDED)
CREATE_SPLIT_JOB_RESPONSES = _create_sorting_responses(_SPLIT_JOB_SCHEMA, _EXAMPLE_SPLIT_SUCCEEDED)
GET_SPLIT_JOB_RESPONSES = _get_sorting_responses(_SPLIT_JOB_SCHEMA, _EXAMPLE_SPLIT_SUCCEEDED)
CREATE_REVIEW_JOB_RESPONSES = _create_sorting_responses(
    _REVIEW_JOB_SCHEMA, _EXAMPLE_REVIEW_SUCCEEDED, queued=_EXAMPLE_REVIEW_QUEUED, document_field="document_ids")
GET_REVIEW_JOB_RESPONSES = _get_sorting_responses(_REVIEW_JOB_SCHEMA, _EXAMPLE_REVIEW_SUCCEEDED)
# 比对不用模型也没有模板：平台 Relay 模式照常提供，404 只有文档一种。
CREATE_COMPARE_JOB_RESPONSES = {
    200: _json("等待窗口内已结束，返回终态任务", _COMPARE_JOB_SCHEMA, _EXAMPLE_COMPARE_SUCCEEDED),
    202: _json("已受理，按 Location 查询任务", _COMPARE_JOB_SCHEMA, _EXAMPLE_COMPARE_QUEUED),
    **_SUBMISSION_ERRORS,
    404: _problem_response("document_ids 指向的文档不存在或无权访问（JOB_NOT_FOUND）"),
    409: _problem_response(_IDEMPOTENCY_IN_USE),
    422: _problem_response(_INVALID_SUBMISSION),
    **_COMMON_ERRORS,
}
GET_COMPARE_JOB_RESPONSES = _get_sorting_responses(_COMPARE_JOB_SCHEMA, _EXAMPLE_COMPARE_SUCCEEDED)

RETRY_AFTER = "2"
MAX_WAIT = 20.0
DEFAULT_PAGE_SIZE = 10
_WAIT_RE = re.compile(r"(?:^|,)\s*wait\s*=\s*(\d+)\s*(?:,|$)", re.I)


def problem(code: str, title: str, status: int, detail: str, *, errors: Optional[Dict[str, List[str]]] = None, instance: Optional[str] = None) -> Dict[str, Any]:
    """对外的 RFC 9457 problem 文档；type 由 code 派生。"""
    body: Dict[str, Any] = {
        "type": f"urn:ai-center:problem:{code.lower()}",
        "title": title,
        "status": status,
        "detail": detail,
        "code": code,
    }
    if instance:
        body["instance"] = instance
    if errors:
        body["errors"] = errors
    return body


def raise_problem(code: str, title: str, status: int, detail: str, *, errors: Optional[Dict[str, List[str]]] = None) -> None:
    raise ProblemError(problem(code, title, status, detail, errors=errors), status)


def raise_for_admission(result: Dict[str, Any]) -> None:
    """把 parse_request_service.admit 的受理结果翻成 problem；受理成功时什么都不做。"""
    status = result.get("status")
    reason = str(result.get("reason") or "")
    if status == "conflict" and "idempotency" in reason:
        raise_problem("IDEMPOTENCY_KEY_REUSED", "幂等键已使用", 422, "同一幂等键对应了不同请求内容")
    if status == "conflict" and reason == "input_overlaps_active_request":
        raise_problem("JOB_IN_PROGRESS", "任务进行中", 409, "这些文档已有进行中的解析任务")
    if status in ("invalid", "limit_exceeded"):
        raise_problem("INVALID_INPUT", "请求参数无效", 422, reason or "解析提交失败")
    if status in ("not_found", "forbidden"):
        raise_problem("JOB_NOT_FOUND", "任务不存在", 404, "文档不存在或无权访问")
    if status == "conflict":
        raise_problem("IDEMPOTENCY_KEY_IN_USE", "资源状态冲突", 409, reason or "请求冲突")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def rfc3339(value: Any) -> Optional[str]:
    """时间统一写成 UTC 的 RFC 3339（以 Z 结尾）；解析不了的原样返回。"""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.replace("+00:00", "Z")
        if text.endswith("Z"):
            return text
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return text
    elif isinstance(value, datetime):
        parsed = value
    else:
        return str(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def expires_at(job: Dict[str, Any]) -> str:
    """可查询截止时间：结束（或最后一次更新、创建）后 7 天。"""
    finished = job.get("finished_at") or job.get("updated_at") or job.get("created_at")
    if isinstance(finished, str):
        try:
            finished = datetime.fromisoformat(finished.replace("Z", "+00:00"))
        except ValueError:
            finished = _now()
    if not isinstance(finished, datetime):
        finished = _now()
    if finished.tzinfo is None:
        finished = finished.replace(tzinfo=timezone.utc)
    return rfc3339(finished + timedelta(days=7)) or rfc3339(_now())


def is_expired(job: Dict[str, Any]) -> bool:
    """是否已过 7 天可查询期。"""
    raw = job.get("finished_at") or job.get("created_at")
    if not raw:
        return False
    try:
        value = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return _now() > value + timedelta(days=7)
    except ValueError:
        return False


def job_status(status: Optional[str]) -> str:
    """Job 的内部 status 对外只有五种；没见过的值按 running 返回。"""
    value = status or "queued"
    mapped = {
        "queued": "queued",
        "pending": "queued",
        "processing": "running",
        "completed": "succeeded",
        "failed": "failed",
        "canceled": "canceled",
    }.get(value)
    if mapped is None:
        logger.warning("未知的任务内部状态 {}, 对外按 running 返回", value)
        return "running"
    return mapped


def job_progress(job: Dict[str, Any]) -> int:
    """进度百分比，夹在 0–100；Job 没记 progress 时按状态给。"""
    value = job.get("progress")
    if value is None:
        value = {"queued": 0, "pending": 5, "processing": 50, "completed": 100, "failed": 100}.get(job.get("status"), 0)
    return max(0, min(100, int(value)))


def wait_seconds(prefer: Optional[str]) -> Optional[float]:
    """`Prefer` 头里的 wait=N 折成秒（上限 20）；没带 Prefer 为 None，带了但没写 wait 为 0。"""
    if not prefer:
        return None
    match = _WAIT_RE.search(prefer)
    if not match:
        return 0.0
    return min(float(match.group(1)), MAX_WAIT)


def prefer_headers(prefer: Optional[str], *, waited: bool = False) -> Dict[str, str]:
    """真的等过了才回 Preference-Applied，原样带回调用方的 Prefer。"""
    headers: Dict[str, str] = {}
    if prefer is not None and waited:
        headers["Preference-Applied"] = prefer
    return headers


_FAILURE_DETAILS = {
    "PARSE_FAILED": "解析失败",
    "EXTRACT_FAILED": "抽取失败",
    "CLASSIFY_FAILED": "分类失败",
    "SPLIT_FAILED": "拆分失败",
    "REVIEW_FAILED": "审核失败",
    "COMPARE_FAILED": "比对失败",
}


def failure_code(job: Dict[str, Any]) -> str:
    spec = job.get("execution_spec")
    capability = spec.get("capability") if isinstance(spec, dict) else None
    code = f"{str(capability or job.get('job_type')).upper()}_FAILED"
    return code if code in _FAILURE_DETAILS else "PARSE_FAILED"


def failure_detail(code: str) -> str:
    return _FAILURE_DETAILS[code]


def job_resource(job: Dict[str, Any], *, result: Any = None, usage: Any = None, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """一行 Job 组装成对外的任务资源：终态带 usage，成功时带 result，extra 是各能力自己的字段。"""
    status = job_status(job.get("status"))
    payload: Dict[str, Any] = {
        "id": str(job.get("job_id") or job.get("id")),
        "status": status,
        "progress": job_progress(job),
        "stage": str(job.get("stage") or "queued"),
        "created_at": rfc3339(job.get("created_at")),
        "updated_at": rfc3339(job.get("updated_at")),
        "started_at": rfc3339(job.get("started_at")),
        "finished_at": rfc3339(job.get("finished_at")),
        "expires_at": expires_at(job),
    }
    if job.get("error") is not None and status in ("failed", "canceled"):
        code = failure_code(job)
        payload["error"] = problem(code, "任务失败", 500, failure_detail(code))
    if status in ("succeeded", "failed", "canceled"):
        payload["usage"] = normalize_usage(
            usage if usage is not None else job.get("usage")
        )
    if result is not None and payload["status"] == "succeeded":
        payload["result"] = result
    if extra:
        payload.update(extra)
    return payload


def is_known_id(value: str) -> bool:
    """本服务只生成 UUID；其他格式的 ID 一定不存在，直接按不存在处理。"""
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def page_offset(token: Optional[str], total: int) -> int:
    """解码 page_token 得到起始页；令牌无效或越界按 INVALID_INPUT 拒绝。"""
    if not token:
        return 0
    try:
        offset = int(base64.urlsafe_b64decode(token.encode() + b"===").decode())
    except Exception:
        raise_problem("INVALID_INPUT", "请求参数无效", 422, "page_token 无效", errors={"page_token": ["必须是有效的分页令牌"]})
    if offset < 0 or offset > total:
        raise_problem("INVALID_INPUT", "请求参数无效", 422, "page_token 超出范围", errors={"page_token": ["分页令牌超出范围"]})
    return offset


def next_page_token(offset: int, total: int) -> Optional[str]:
    """还有后续页时给出下一次的 page_token，否则为 None。"""
    if offset >= total:
        return None
    return base64.urlsafe_b64encode(str(offset).encode()).decode().rstrip("=")


def batch_resource(request_id: str, items: List[Dict[str, Any]], *, created_at: Any = None) -> Dict[str, Any]:
    """一批解析任务的条目组装成批次资源；条目是否已全部结束的等待在路由里做。"""
    statuses = [job_status(item.get("status")) for item in items]
    if any(item_status in ("queued", "running") for item_status in statuses):
        status = "running"
    elif items and all(item_status in ("succeeded", "failed", "canceled") for item_status in statuses):
        status = "succeeded"
    else:
        status = "failed"
    created = rfc3339(created_at) or min((rfc3339(item.get("created_at")) for item in items if item.get("created_at")), default=None) or rfc3339(_now())
    updated = max((rfc3339(item.get("updated_at")) for item in items if item.get("updated_at")), default=None) or created
    expires = min((expires_at(item) for item in items), default=None) or rfc3339(_now() + timedelta(days=7))
    result = {"id": request_id, "status": status, "progress": 100 if status == "succeeded" else 0, "stage": str(items[0].get("status") if items else "queued"), "created_at": created, "updated_at": updated, "expires_at": expires, "counts": {"total": len(items), "succeeded": sum(item_status == "succeeded" for item_status in statuses), "failed": sum(item_status in ("failed", "canceled") for item_status in statuses)}, "items": [{"index": index, "file_name": item.get("file_name") or "", "document_id": item.get("document_id"), "job_id": item.get("job_id"), "status": job_status(item.get("status")), "error": (problem("PARSE_FAILED", "任务失败", 500, "解析失败") if item.get("error") else None)} for index, item in enumerate(items)], "error": None}
    if status in ("succeeded", "failed"):
        # 批次只含解析任务，解析服务不报告 token。
        result["usage"] = zero_usage()
    return result
