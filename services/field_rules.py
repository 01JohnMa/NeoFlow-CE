"""Explicit immutable field rule versions; resolved only at admission, no IO."""
from types import MappingProxyType
from services.extract_provenance import fingerprint

# Never edit a released version: add a new (id, version) entry instead.
RULES = MappingProxyType({
    ("text.full_content", "1"): (
        "本字段内容保真规则（只约束输出详略，字段含义和取值范围仍按标签及整体说明）："
        "按原文顺序完整保留所选内容，包括条件、例外、阈值、单位和括号说明。"
        "不得概括删减、合并或补充原文不存在的内容。"
        "关于概括或删减的冲突要求以本规则为准；原文无依据仍遵循平台空值政策。"
    ),
})


class FieldRuleError(ValueError):
    pass


def apply_field_rule(node, reference):
    if not isinstance(reference, dict) or set(reference) != {"id", "version"}:
        raise FieldRuleError("rule_ref 必须且只包含 id 和 version")
    if any(not isinstance(reference[k], str) or not reference[k] or reference[k].strip() != reference[k]
           for k in ("id", "version")):
        raise FieldRuleError("rule_ref.id/version 必须是非空字符串，不支持隐式版本")
    identity = (reference["id"], reference["version"])
    if identity not in RULES:
        raise FieldRuleError(f"未知字段规则或版本：{identity[0]}@{identity[1]}")
    instruction = RULES[identity]
    frozen = {**reference, "sha256": fingerprint({**reference, "instruction": instruction})}
    return {**node, "description": node["description"] + "\n" + instruction,
            "x-neoflow-field-rule": {**frozen, "source_description": node["description"]}}
