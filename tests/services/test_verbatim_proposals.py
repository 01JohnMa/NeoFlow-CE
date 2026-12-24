"""逐字字段建议的 lint 规则与模型合并测试；模型用假回调替换，不调真实模型。"""

import pytest

from services.verbatim_proposals import propose_verbatim_fields


def _definition(properties, ui=None):
    return {
        "target": "per_doc",
        "data_schema": {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        },
        "ui": ui or {},
        "extraction_strategy": "full_document",
    }


def _classify(mapping=None, *, error=None):
    """假模型回调：记录收到的字段，返回 {key: (kind, reason)} 或抛错。"""
    calls = []

    async def classify(fields):
        calls.append(fields)
        if error is not None:
            raise error
        return dict(mapping or {})

    classify.calls = calls
    return classify


def _rows(result):
    return {row["key"]: row for row in result["fields"]}


# ---------- lint 优先级 ----------


@pytest.mark.asyncio
async def test_normalized_by_schema_keyword_and_words():
    result = await propose_verbatim_fields(
        _definition(
            {
                "dose_level": {"type": "string", "enum": ["1mg", "2mg"]},
                "dose_desc": {"type": "string", "description": "剂量归一为毫克"},
                "visit_date": {"type": ["string", "null"], "description": "访视日期，格式为 YYYY-MM-DD"},
            }
        )
    )
    rows = _rows(result)
    for key in ("dose_level", "dose_desc", "visit_date"):
        assert rows[key]["kind"] == "normalized"
        assert rows[key]["propose"] is False
    assert "enum" in rows["dose_level"]["reason"]
    assert "归一" in rows["dose_desc"]["reason"]
    assert "格式为" in rows["visit_date"]["reason"]


@pytest.mark.asyncio
async def test_reasoned_word_blocks_verbatim():
    result = await propose_verbatim_fields(
        _definition({"ae_summary": {"type": "string", "description": "各中心不良事件汇总统计"}})
    )
    row = _rows(result)["ae_summary"]
    assert row["kind"] == "reasoned"
    assert row["propose"] is False
    assert "汇总" in row["reason"]


@pytest.mark.asyncio
async def test_short_fields_rank_above_verbatim_hints():
    result = await propose_verbatim_fields(
        _definition(
            {
                "nmpa_accept_no": {"type": "string", "description": "国家药监局受理号"},
                "project_owner_email": {"type": "string", "description": "原文中的邮箱。"},
                "planned_end_date__raw": {"type": "string", "description": "计划结束日期（原文）"},
            }
        )
    )
    rows = _rows(result)
    for key in ("nmpa_accept_no", "project_owner_email", "planned_end_date__raw"):
        assert rows[key]["kind"] == "short"
        assert rows[key]["propose"] is False
    # planned_end_date__raw：__raw 后缀不能越过短值判断。
    assert "日期" in rows["planned_end_date__raw"]["reason"]


@pytest.mark.asyncio
async def test_verbatim_hints_propose_marking():
    result = await propose_verbatim_fields(
        _definition(
            {
                "inclusion_criteria": {
                    "type": "string",
                    "description": "入选标准；按原文编号逐条保留，不能合并、改写、跳项或只输出部分条目。",
                },
                "indication__raw": {"type": "string", "description": "适应症"},
            }
        )
    )
    rows = _rows(result)
    for key in ("inclusion_criteria", "indication__raw"):
        assert rows[key]["kind"] == "verbatim"
        assert rows[key]["propose"] is True
        assert rows[key]["by"] == "lint"
    assert "逐条" in rows["inclusion_criteria"]["reason"]
    assert "__raw" in rows["indication__raw"]["reason"]


@pytest.mark.asyncio
async def test_negated_reasoning_phrase_is_a_verbatim_cue():
    # 「不得概括删减」是在要求逐字，『概括』不能当成推理线索（真实模板的次要终点指标）。
    result = await propose_verbatim_fields(
        _definition(
            {
                "secondary_endpoint": {
                    "type": "string",
                    "description": "次要终点指标；按原文顺序完整提取所有条目，保留各项定义和时间点。不得概括删减、合并或漏项。",
                },
                "ae_summary": {"type": "string", "description": "各中心不良事件汇总统计"},
            }
        )
    )
    rows = _rows(result)
    assert rows["secondary_endpoint"]["kind"] == "verbatim"
    assert rows["secondary_endpoint"]["propose"] is True
    # 不带逐字线索的推理字段仍然按推理判。
    assert rows["ae_summary"]["kind"] == "reasoned"


@pytest.mark.asyncio
async def test_full_name_is_not_verbatim():
    result = await propose_verbatim_fields(
        _definition(
            {
                "study_title_full": {"type": "string", "description": "研究项目完整名称，通常在方案封面。"},
                "project_full_name": {"type": "string", "description": "研究项目完整名称，通常在方案封面。"},
            }
        )
    )
    rows = _rows(result)
    for row in rows.values():
        assert row["propose"] is False
    assert rows["study_title_full"]["kind"] == "unsure"
    assert rows["project_full_name"]["kind"] == "short"


@pytest.mark.asyncio
async def test_marked_field_reported_as_marked():
    result = await propose_verbatim_fields(
        _definition(
            {
                "inclusion_criteria": {
                    "type": "string",
                    "description": "入选标准",
                    "x-neoflow-verbatim": True,
                }
            }
        )
    )
    row = _rows(result)["inclusion_criteria"]
    assert row["kind"] == "marked"
    assert row["propose"] is False
    assert row["by"] == "none"


# ---------- 字段收集 ----------


@pytest.mark.asyncio
async def test_only_top_level_strings_in_properties_order():
    definition = _definition(
        {
            "study_title": {"type": "string", "description": "研究项目名称"},
            "subject_count": {"type": "number", "description": "受试者数量"},
            "criteria_list": {"type": "array", "items": {"type": "string"}, "description": "标准条目"},
            "nested": {
                "type": "object",
                "properties": {"inner": {"type": "string", "description": "嵌套说明"}},
                "additionalProperties": False,
            },
            "optional_note": {"type": ["null", "string"], "description": "备注"},
        },
        ui={"/properties/study_title": {"label": "研究题目"}},
    )
    result = await propose_verbatim_fields(definition)
    assert [row["key"] for row in result["fields"]] == ["study_title", "optional_note"]
    assert result["fields"][0]["label"] == "研究题目"
    assert result["fields"][1]["label"] == "optional_note"
    assert result["fields"][1]["type"] == ["null", "string"]


# ---------- 模型合并 ----------


@pytest.mark.asyncio
async def test_marked_fields_not_sent_to_model():
    classify = _classify({"plain_field": ("unsure", "无线索")})
    result = await propose_verbatim_fields(
        _definition(
            {
                "marked_field": {"type": "string", "description": "入选标准", "x-neoflow-verbatim": True},
                "plain_field": {"type": "string", "description": "备注"},
            }
        ),
        use_model=True,
        classify=classify,
    )
    assert [field["key"] for field in classify.calls[0]] == ["plain_field"]
    rows = _rows(result)
    assert rows["marked_field"]["kind"] == "marked"
    assert rows["marked_field"]["by"] == "none"
    assert result["model"] == "ok"


@pytest.mark.asyncio
async def test_model_cannot_override_normalized():
    classify = _classify({"dose_level": ("verbatim", "像原文段落")})
    result = await propose_verbatim_fields(
        _definition({"dose_level": {"type": "string", "enum": ["1mg", "2mg"]}}),
        use_model=True,
        classify=classify,
    )
    row = _rows(result)["dose_level"]
    assert row["kind"] == "normalized"
    assert row["propose"] is False
    assert row["by"] == "lint"


@pytest.mark.asyncio
async def test_model_cannot_override_reasoned():
    classify = _classify({"ae_summary": ("verbatim", "长段")})
    result = await propose_verbatim_fields(
        _definition({"ae_summary": {"type": "string", "description": "各中心不良事件汇总统计"}}),
        use_model=True,
        classify=classify,
    )
    row = _rows(result)["ae_summary"]
    assert row["kind"] == "reasoned"
    assert row["propose"] is False
    assert row["by"] == "lint"


@pytest.mark.asyncio
async def test_verbatim_agreed_by_both():
    classify = _classify({"inclusion_criteria": ("verbatim", "原文长段")})
    result = await propose_verbatim_fields(
        _definition(
            {
                "inclusion_criteria": {
                    "type": "string",
                    "description": "入选标准；按原文编号逐条保留，不能合并、改写、跳项或只输出部分条目。",
                }
            }
        ),
        use_model=True,
        classify=classify,
    )
    row = _rows(result)["inclusion_criteria"]
    assert row["kind"] == "verbatim"
    assert row["propose"] is True
    assert row["by"] == "both"
    assert "逐条" in row["reason"]  # reason 用 lint 的


@pytest.mark.asyncio
async def test_verbatim_kept_when_model_unsure_or_missing():
    classify = _classify({"answered": ("unsure", "不好判断")})
    result = await propose_verbatim_fields(
        _definition(
            {
                "answered": {"type": "string", "description": "入选标准，逐条保留"},
                "missing": {"type": "string", "description": "排除标准，逐条保留"},
            }
        ),
        use_model=True,
        classify=classify,
    )
    rows = _rows(result)
    for key in ("answered", "missing"):  # 显式 unsure 与缺答都当作 unsure
        assert rows[key]["kind"] == "verbatim"
        assert rows[key]["propose"] is True
        assert rows[key]["by"] == "lint"


@pytest.mark.asyncio
async def test_disputed_when_model_disagrees():
    classify = _classify({"inclusion_criteria": ("short", "值很短")})
    result = await propose_verbatim_fields(
        _definition(
            {
                "inclusion_criteria": {
                    "type": "string",
                    "description": "入选标准，逐条保留",
                }
            }
        ),
        use_model=True,
        classify=classify,
    )
    row = _rows(result)["inclusion_criteria"]
    assert row["kind"] == "disputed"
    assert row["propose"] is False
    assert row["by"] == "none"
    assert row["reason"] == "规则认为逐字，模型认为short：值很短"


@pytest.mark.asyncio
async def test_short_not_promoted_by_model():
    # 真实模板里模型会把 planned_end_date__raw（原文日期）说成逐字；短值照抄收益小，规则说了算。
    classify = _classify({"nmpa_accept_no": ("verbatim", "受理号区域为原文段落")})
    result = await propose_verbatim_fields(
        _definition({"nmpa_accept_no": {"type": "string", "description": "受理号"}}),
        use_model=True,
        classify=classify,
    )
    row = _rows(result)["nmpa_accept_no"]
    assert row["kind"] == "short"
    assert row["propose"] is False
    assert row["by"] == "lint"


@pytest.mark.asyncio
async def test_unsure_promoted_by_model():
    classify = _classify({"plain_field": ("verbatim", "原文长段")})
    result = await propose_verbatim_fields(
        _definition({"plain_field": {"type": "string", "description": "备注"}}),
        use_model=True,
        classify=classify,
    )
    row = _rows(result)["plain_field"]
    assert row["kind"] == "verbatim"
    assert row["propose"] is True
    assert row["by"] == "model"


@pytest.mark.asyncio
async def test_short_and_unsure_kept_when_model_disagrees():
    classify = _classify({"nmpa_accept_no": ("normalized", "编号"), "plain_field": ("reasoned", "汇总")})
    result = await propose_verbatim_fields(
        _definition(
            {
                "nmpa_accept_no": {"type": "string", "description": "受理号"},
                "plain_field": {"type": "string", "description": "备注"},
            }
        ),
        use_model=True,
        classify=classify,
    )
    rows = _rows(result)
    assert rows["nmpa_accept_no"]["kind"] == "short"
    assert rows["nmpa_accept_no"]["propose"] is False
    assert rows["nmpa_accept_no"]["by"] == "lint"
    assert rows["plain_field"]["kind"] == "unsure"
    assert rows["plain_field"]["by"] == "none"


@pytest.mark.asyncio
async def test_extra_and_invalid_answers_treated_as_unsure():
    classify = _classify(
        {
            "ghost_field": ("verbatim", "多余字段"),
            "inclusion_criteria": ("weird", "非法 kind"),
            "plain_field": ("verbatim", "原文长段"),
        }
    )
    result = await propose_verbatim_fields(
        _definition(
            {
                "inclusion_criteria": {"type": "string", "description": "入选标准，逐条保留"},
                "plain_field": {"type": "string", "description": "备注"},
            }
        ),
        use_model=True,
        classify=classify,
    )
    assert [row["key"] for row in result["fields"]] == ["inclusion_criteria", "plain_field"]
    rows = _rows(result)
    assert rows["inclusion_criteria"]["kind"] == "verbatim"  # 非法 kind 当 unsure，维持 lint
    assert rows["inclusion_criteria"]["by"] == "lint"
    assert rows["plain_field"]["kind"] == "verbatim"
    assert rows["plain_field"]["by"] == "model"


@pytest.mark.asyncio
async def test_model_error_falls_back_to_lint():
    classify = _classify(error=RuntimeError("模型网关超时"))
    definition = _definition(
        {
            "inclusion_criteria": {"type": "string", "description": "入选标准，逐条保留"},
            "plain_field": {"type": "string", "description": "备注"},
        }
    )
    result = await propose_verbatim_fields(definition, use_model=True, classify=classify)
    assert result["model"] == "error"
    assert "模型网关超时" in result["model_error"]
    assert len(result["model_error"]) <= 200
    lint_only = await propose_verbatim_fields(definition)
    assert result["fields"] == lint_only["fields"]


@pytest.mark.asyncio
async def test_classify_not_called_without_model():
    classify = _classify(error=AssertionError("use_model=False 时不应调用 classify"))
    result = await propose_verbatim_fields(
        _definition({"plain_field": {"type": "string", "description": "备注"}}),
        use_model=False,
        classify=classify,
    )
    assert result["model"] == "off"
    assert result["model_error"] is None
    assert classify.calls == []


@pytest.mark.asyncio
async def test_all_marked_skips_model_but_reports_ok():
    classify = _classify(error=AssertionError("全部已标记时不应调用模型"))
    result = await propose_verbatim_fields(
        _definition(
            {
                "marked_field": {"type": "string", "description": "入选标准", "x-neoflow-verbatim": True},
            }
        ),
        use_model=True,
        classify=classify,
    )
    assert result["model"] == "ok"
    assert result["model_error"] is None
    assert classify.calls == []
