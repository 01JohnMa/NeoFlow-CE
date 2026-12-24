"""逐字字段建议（只读顾问）：判断 definition 顶层 string 字段是否该标记
`x-neoflow-verbatim`。不落库、不改配置，只返回建议与原因。

规则判定（lint）永远跑，按优先级命中即停：已有标记 > 归一 > 推理 > 短值 >
逐字线索 > 无线索。`?model=1` 时再让模型判一遍（走抽取同一条调用路径），两边
按合并表出结论（lint 的 normalized/reasoned 不能被模型推翻）；模型调用失败时
退回只用 lint 的结果。

背景：标记 verbatim 后抽取阶段模型不再抄写该字段，而是回 {start,end} 两个
块编号，程序从原文切片——长段原文（如入选/排除标准）省输出 token，代价是
模型可能圈错边界，所以短值、归一值、推理值都不该标。
"""

from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from services.extract_configuration import escape_pointer_token, validate_extract_definition
from services.extract_prompt import strict_json_loads
from services.llm_invoke import invoke_llm_with_retry

# 归一 / 格式转换类（不该标）：schema 带 enum/const/format，或说明含这些词。
NORMALIZED_WORDS = (
    "归一",
    "候选值",
    "标准化",
    "统一为",
    "统一格式",
    "格式为",
    "转换为",
    "映射",
    "输出 YYYY",
    "YYYY-MM-DD",
)
# 推理 / 计算汇总类（不该标）。
REASONED_WORDS = (
    "计算",
    "换算",
    "汇总",
    "统计",
    "概述",
    "概括",
    "总结",
    "推导",
    "推断",
    "判断",
    "比较",
    "综合",
)
# 短值字段名后缀与本身（不该标）：名称、编号、日期、邮箱、电话等。
SHORT_SUFFIXES = (
    "_date",
    "_no",
    "_id",
    "_code",
    "_email",
    "_phone",
    "_mobile",
    "_num",
    "_number",
    "_count",
    "_name",
    "_version",
)
SHORT_NAMES = ("email", "phone", "date", "name", "id")
SHORT_WORDS = (
    "邮箱",
    "手机号",
    "电话",
    "批件号",
    "受理号",
    "登记号",
    "版本号",
    "简称",
    "姓名",
    "日期",
)
# 逐字线索（建议标）。注意「完整」单独出现不算（「研究项目完整名称」是名称），
# 所以词表只收「完整提取/完整保留」这类完整短语。
VERBATIM_WORDS = (
    "逐字",
    "逐条",
    "原文",
    "照抄",
    "不得改写",
    "不能改写",
    "不改写",
    "完整提取",
    "完整保留",
    "所有条目",
    "全部条目",
    "不得概括",
    "不能概括",
    "不得合并",
    "不能合并",
    "不得删减",
    "全文",
)

# 模型可以回答的四种类别。
MODEL_KINDS = frozenset({"verbatim", "normalized", "reasoned", "short"})


def _is_string_type(node_type: Any) -> bool:
    """顶层 string 字段：type 为 "string" 或 ["string","null"]（顺序不限）。"""
    if node_type == "string":
        return True
    return isinstance(node_type, list) and set(node_type) == {"string", "null"}


def _ui_label(ui: Dict[str, Any], key: str) -> str:
    metadata = ui.get(f"/properties/{escape_pointer_token(key)}")
    if isinstance(metadata, dict):
        label = metadata.get("label")
        if isinstance(label, str) and label:
            return label
    return key


def _hit_word(description: str, words) -> Optional[str]:
    for word in words:
        if word in description:
            return word
    return None


def _without_verbatim_cues(description: str) -> str:
    """去掉逐字线索短语再查归一 / 推理 / 短值词：「不得概括删减」「不能合并、改写」
    是在要求逐字，里面的『概括』不能当成推理线索。"""
    text = description
    for word in VERBATIM_WORDS:
        text = text.replace(word, "")
    return text


def _lint_field(key: str, node: Dict[str, Any], description: str, marked: bool):
    """按优先级判定单个顶层 string 字段；返回 (kind, propose, by, reason)。"""
    if marked:
        return "marked", False, "none", "已标记 x-neoflow-verbatim"
    cue_text = _without_verbatim_cues(description)
    # 2. 归一：schema 关键字优先（比说明更硬的信号），再查归一类词。
    for keyword in ("enum", "const", "format"):
        if keyword in node:
            return "normalized", False, "none", f"schema 带 {keyword}，取值需归一"
    word = _hit_word(cue_text, NORMALIZED_WORDS)
    if word:
        return "normalized", False, "none", f"说明含『{word}』"
    # 3. 推理。
    word = _hit_word(cue_text, REASONED_WORDS)
    if word:
        return "reasoned", False, "none", f"说明含『{word}』"
    # 4. 短值：字段名后缀 / 字段名本身 / 说明词。__raw 不能越过这一步。
    for suffix in SHORT_SUFFIXES:
        if key.endswith(suffix):
            return "short", False, "none", f"字段名以 {suffix} 结尾，是短值"
    if key in SHORT_NAMES:
        return "short", False, "none", f"字段名是 {key}，是短值"
    word = _hit_word(cue_text, SHORT_WORDS)
    if word:
        return "short", False, "none", f"说明含『{word}』，是短值"
    # 5. 逐字线索：__raw 后缀或说明词。
    if key.endswith("__raw"):
        return "verbatim", True, "lint", "字段名以 __raw 结尾，通常要求原文"
    word = _hit_word(description, VERBATIM_WORDS)
    if word:
        return "verbatim", True, "lint", f"说明含『{word}』"
    # 6. 无线索。
    return "unsure", False, "none", "说明里没有明显线索"


VERBATIM_CLASSIFIER_INSTRUCTIONS = """你是抽取模板的字段分类助手。逐个判断给出的 string 字段是否适合标记为「逐字字段」（x-neoflow-verbatim=true）：标记后抽取阶段模型不再抄写字段内容，而是回 {start,end} 两个块编号，程序从原文切出正文。
四种类别：
- verbatim：内容是原文里的一长段、要求照抄原文的字段（入选标准、排除标准、长段描述、以 __raw 结尾要求原文的字段）。
- normalized：取值需要归一或转换格式的字段（候选值/枚举、YYYY-MM-DD 等固定格式），不能逐字照抄。
- reasoned：取值需要计算、汇总、比较、概括等推理的字段，不是原文片段。
- short：值很短的字段（名称、编号、日期、邮箱、电话等），照抄原文收益小。
对给出的每个字段返回一项：key（原样返回）、kind（只能是 verbatim/normalized/reasoned/short 之一）、reason（一句中文说明）。不要返回没给出的字段，不要输出其他内容。"""


class VerbatimFieldClassification(BaseModel):
    """单个字段的模型判定；kind 用 str，非法值在合并侧当作没答。"""

    key: str
    kind: str
    reason: str = ""


class VerbatimClassification(BaseModel):
    fields: List[VerbatimFieldClassification] = Field(default_factory=list)


def _type_label(node_type: Any) -> str:
    if isinstance(node_type, list):
        return "/".join(str(item) for item in node_type)
    return str(node_type)


async def model_classify(fields: List[Dict[str, str]]) -> Dict[str, Tuple[str, str]]:
    """把待判字段交给模型（和抽取同一条调用路径，json_object 模式）；返回 {key: (kind, reason)}。

    多出来的 key 忽略、kind 不在四类内的条目丢弃——两者在合并侧都等价于
    该字段模型没答（当作 unsure）。
    """
    if not fields:
        return {}
    lines = "\n".join(
        f"{field['key']} | {_type_label(field.get('type'))} | {field.get('description') or '无'}"
        for field in fields
    )
    prompt = (
        f"{VERBATIM_CLASSIFIER_INSTRUCTIONS}\n\n"
        '只返回一个 JSON 对象，形如 {"fields": [{"key": "字段 key", '
        '"kind": "verbatim|normalized|reasoned|short", "reason": "一句中文"}]}。\n\n'
        f"字段列表（key | 类型 | 说明）：\n{lines}"
    )
    payload = strict_json_loads(await invoke_llm_with_retry(prompt))
    if not isinstance(payload, dict):
        raise ValueError("模型返回的不是 JSON 对象")
    parsed = VerbatimClassification.model_validate(payload)
    answers: Dict[str, Tuple[str, str]] = {}
    for item in parsed.fields:
        if item.kind in MODEL_KINDS and item.key not in answers:
            answers[item.key] = (item.kind, item.reason)
    return answers


def _merge_model(rows: List[Dict[str, Any]], answers: Dict[str, Tuple[str, str]]) -> None:
    """按合并表用模型结果调整 lint 行；缺答/多答/非法 kind 都当作 unsure。"""
    for row in rows:
        kind = row["kind"]
        if kind == "marked":
            continue
        answer = answers.get(row["key"])
        if answer is not None:
            model_kind, model_reason = answer
        else:
            model_kind, model_reason = "unsure", ""
        if model_kind not in MODEL_KINDS:
            model_kind, model_reason = "unsure", ""
        if kind in ("normalized", "reasoned", "short"):
            # 模型不能推翻这三类（短值如 *__raw 日期照抄收益小、还容易多切）；结论仍由 lint 背书。
            row["by"] = "lint"
        elif kind == "verbatim":
            if model_kind == "verbatim":
                row["by"] = "both"
            elif model_kind != "unsure":
                row["kind"] = "disputed"
                row["propose"] = False
                row["by"] = "none"
                row["reason"] = f"规则认为逐字，模型认为{model_kind}：{model_reason}"
            # 模型 unsure：维持 lint 结论。
        elif model_kind == "verbatim":
            # 规则没线索、模型认为该标：可以提议，由人确认。
            row["kind"] = "verbatim"
            row["propose"] = True
            row["by"] = "model"
            row["reason"] = f"仅模型认为逐字：{model_reason}"
        # unsure 且模型不认为逐字：维持 lint 原样。


async def propose_verbatim_fields(
    definition: Any,
    *,
    use_model: bool = False,
    classify=None,
) -> Dict[str, Any]:
    """对 definition 的顶层 string 字段逐个给出逐字标记建议；只读，不落库。"""
    validated = validate_extract_definition(definition)
    schema = validated["data_schema"]
    ui = validated.get("ui", {})
    rows: List[Dict[str, Any]] = []
    pending: List[Dict[str, str]] = []
    for key, node in (schema.get("properties") or {}).items():
        if not isinstance(node, dict) or not _is_string_type(node.get("type")):
            continue
        description = node.get("description")
        if not isinstance(description, str):
            description = ""
        marked = node.get("x-neoflow-verbatim") is True
        kind, propose, by, reason = _lint_field(key, node, description, marked)
        rows.append(
            {
                "key": key,
                "label": _ui_label(ui, key),
                "type": node.get("type"),
                "kind": kind,
                "propose": propose,
                "by": by,
                "reason": reason,
            }
        )
        if not marked:
            pending.append({"key": key, "type": node.get("type"), "description": description})

    model_state = "off"
    model_error: Optional[str] = None
    if use_model:
        model_state = "ok"
        if pending:
            classifier = classify if classify is not None else model_classify
            try:
                answers = await classifier(pending) or {}
            except Exception as exc:  # 模型失败不阻塞建议：退回只用 lint。
                model_state = "error"
                model_error = (str(exc) or exc.__class__.__name__)[:200]
            else:
                _merge_model(rows, answers)
    return {"model": model_state, "model_error": model_error, "fields": rows}
