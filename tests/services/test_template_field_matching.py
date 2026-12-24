"""调用方字段按模板继承说明（ADR-0032）：同键或同层唯一同名/别名，且类型、名称、选项都对得上才继承，其余只按名称并记入字段库。模板其余字段一并抽取（ADR-0048）。"""
import json
from pathlib import Path

import pytest

from services.caller_contract import normalize_fields
from services.caller_field_set import compile_caller_field_set
from services.extract_provenance import fingerprint
from services.extract_schema import check_schema
from services.field_matching import ANNOTATION
from services.template_field_matching import labels_compatible, library_rows

ROOT = Path(__file__).resolve().parents[2]


def revision():
    return {"id": "rev-1", "definition": {"data_schema": {"type": "object", "properties": {
        "name": {"type": "string", "description": "原文中的正式名称，不输出简称"},
        "start": {"type": "string", "format": "date", "description": "计划开始日期；原文只有年-月时取该月1日"},
        "scope": {"type": "string", "enum": ["国内", "国际"], "description": "仅国内开展选「国内」，涉及国外选「国际」"},
        "blind": {"type": "string", "enum": ["开放", "双盲", "双盲双模拟"], "description": "盲法。"},
        "plain": {"type": "string", "description": ""},
        "products": {"type": "array", "description": "逐行抽取对照产品；应急用药不属于对照产品", "items": {
            "type": "object", "required": ["name"], "additionalProperties": False, "properties": {
                "name": {"type": "string", "description": "原文有依据的产品名称。"},
                "form": {"type": "string", "description": "剂型。"}}}},
        "nmpa_acceptance_no": {"type": "string", "description": "NMPA 受理号原文"},
    }}, "ui": {"/properties/name": {"label": "项目名称", "aliases": ["试验简称"]},
               "/properties/start": {"label": "计划开始日期"},
               "/properties/scope": {"label": "项目范围"}, "/properties/blind": {"label": "盲法"},
               "/properties/products": {"label": "对照产品"},
               "/properties/products/items/properties/name": {"label": "名称"},
               "/properties/products/items/properties/form": {"label": "剂型"},
               "/properties/nmpa_acceptance_no": {"label": "NMPA受理号", "order": 3,
                                                   "aliases": ["受理号", "nmpa number"]}}}}


def compile_fields(fields, rev=None):
    fields = normalize_fields(fields)
    definition = compile_caller_field_set(json.dumps({"fields": fields}, ensure_ascii=False), root_instruction="以原文为准",
                                          published_revision=rev or revision(), match_template=True)
    return fields, definition


def record(definition, path):
    return definition["field_matching"]["fields"]["/properties/" + path]


@pytest.mark.parametrize("first,second,expected", [
    ("涉及人类遗传资源审核与备案情况", "人类遗传资源审核备案情况", True),
    ("日期", "NMPA日期", True),
    ("项目 名称：", "项目名称", True),
    ("ＮＭＰＡ日期", "nmpa日期", True),
    ("研究中心数据量", "总设计例数", False),
    ("项目编号", "项目名称", False),
])
def test_label_rule(first, second, expected):
    assert labels_compatible(first, second) is expected


def test_same_key_with_compatible_label_inherits_and_freezes_the_revision():
    _, definition = compile_fields([{"key": "name", "label": "项目名称（全称）", "type": "string"},
                                    {"key": "start", "label": "开始日期", "type": "date", "format": "yyyy-MM-dd"}])
    schema = definition["data_schema"]
    assert schema["properties"]["name"]["description"] == "原文中的正式名称，不输出简称"
    assert schema["properties"]["start"]["description"].startswith("计划开始日期；")
    assert record(definition, "name") == {"status": "matched", "source": "exact_key", "standard_key": "name", "reason": ""}
    audit = definition["field_matching"]
    assert audit["mode"] == "template_v1" and audit["revision_id"] == "rev-1" and len(audit["catalog_sha256"]) == 64
    assert ANNOTATION not in schema and not check_schema(schema)


def test_verbatim_marker_is_inherited_with_the_description_only():
    # Callers send names, not markers: without this the template's marker never reaches a real request.
    from services.template_field_matching import _match
    template = {"criteria": {"type": "string", "description": "按原文逐条保留", "x-neoflow-verbatim": True}}
    node = {"criteria": {"type": "string", "description": "入选标准"}}
    ui = {"/properties/criteria": {"label": "入选标准"}}
    entry = {"key": "criteria", "label": "入选标准"}
    matched = _match([entry], node, template, ui, "/properties/", "/properties/", {}, False)
    assert matched["criteria"]["x-neoflow-verbatim"] is True
    own = _match([{**entry, "description": "只概括成一句话"}], node, template, ui, "/properties/", "/properties/", {}, False)
    assert "x-neoflow-verbatim" not in own["criteria"]


@pytest.mark.parametrize("entry,reason", [
    ({"key": "name", "label": "项目编号", "type": "string"}, "label_conflict"),
    ({"key": "start", "label": "计划开始日期", "type": "string"}, "type_conflict"),
    ({"key": "name", "label": "项目名称", "type": "enum", "options": ["甲"]}, "type_conflict"),
    ({"key": "scope", "label": "项目范围", "type": "enum", "options": ["国内", "港澳台"]}, "option_conflict"),
    ({"key": "blind", "label": "盲法", "type": "enum", "options": ["开放", "双盲"]}, "no_standard_description"),
    ({"key": "plain", "type": "string"}, "no_standard_description"),
    ({"key": "name1234", "label": "院内编号", "type": "string"}, "new_field"),
    ({"key": "local", "label": "本地", "type": "string", "standard_key": "missing"}, "unknown_standard"),
    ({"key": "name", "label": "项目名称", "type": "string", "description": "只取简称"}, "caller_override"),
    ({"key": "name", "label": "项目名称", "type": "string", "resolution": "free"}, "caller_override"),
    ({"key": "name", "label": "项目名称", "type": "string", "rule_ref": {"id": "text.full_content", "version": "1"}},
     "caller_override"),
])
def test_fields_that_do_not_line_up_keep_their_own_label(entry, reason):
    fields, definition = compile_fields([entry])
    assert record(definition, entry["key"])["reason"] == reason
    node = definition["data_schema"]["properties"][entry["key"]]
    if reason == "caller_override" and "description" in entry:
        assert node["description"] == "只取简称"
    elif reason != "caller_override":
        assert node["description"] == entry.get("label", entry["key"])
    recorded = [row["reason"] for row in library_rows(definition["field_matching"], fields,
                                                      definition["data_schema"]["properties"])]
    assert recorded == ([reason] if reason in {"label_conflict", "type_conflict", "option_conflict", "new_field",
                                                "unknown_standard"} else [])


def test_key_only_field_and_explicit_standard_key_skip_the_label_check():
    _, definition = compile_fields([{"key": "name"}, {"key": "full_name", "label": "全称", "type": "string",
                                                      "standard_key": "name"}])
    assert record(definition, "name")["status"] == "matched"
    assert record(definition, "full_name") == {"status": "matched", "source": "explicit_key", "standard_key": "name",
                                               "reason": ""}


def test_caller_options_are_kept_when_the_description_names_none_they_lack():
    _, definition = compile_fields([{"key": "scope", "label": "项目范围", "type": "enum", "options": ["国际", "国内", "其他"]}])
    node = definition["data_schema"]["properties"]["scope"]
    assert node["enum"] == ["国际", "国内", "其他"] and node["description"].startswith("仅国内开展")


def test_object_rows_inherit_parent_and_matching_children_and_record_new_children():
    fields, definition = compile_fields([{"key": "products", "label": "对照产品", "type": "product[]", "itemFields": [
        {"key": "name", "label": "名称", "type": "string"},
        {"key": "maker", "label": "生产厂家", "type": "string"},
        {"key": "form", "label": "剂型", "type": "string"}]}])
    node = definition["data_schema"]["properties"]["products"]
    children = node["items"]["properties"]
    assert node["description"].startswith("逐行抽取对照产品")
    assert children["name"]["description"] == "原文有依据的产品名称。"
    assert children["maker"]["description"] == "生产厂家" and children["form"]["description"] == "剂型"
    assert "required" not in node["items"]
    audit = definition["field_matching"]["fields"]
    assert audit["/properties/products/items/properties/name"]["source"] == "parent"
    assert audit["/properties/products/items/properties/form"]["reason"] == "no_standard_description"
    rows = library_rows(definition["field_matching"], fields, definition["data_schema"]["properties"])
    assert [(row["path"], row["reason"], row["label"]) for row in rows] == [
        ("/properties/products/items/properties/maker", "new_field", "生产厂家")]
    assert len(rows[0]["shape_sha256"]) == 64 and rows[0]["node"] == children["maker"]


def test_mismatched_parent_is_recorded_once_without_its_children():
    fields, definition = compile_fields([{"key": "products", "label": "对照产品", "type": "object", "itemFields": [
        {"key": "name", "label": "名称", "type": "string"}]}])
    assert record(definition, "products")["reason"] == "type_conflict"
    rows = library_rows(definition["field_matching"], fields, definition["data_schema"]["properties"])
    assert [row["path"] for row in rows] == ["/properties/products"]


def test_different_key_same_name_inherits_by_unique_alias():
    _, definition = compile_fields([{"key": "project_name", "label": "项目名称", "type": "string"}])
    node = definition["data_schema"]["properties"]["project_name"]
    assert node["description"] == "原文中的正式名称，不输出简称"
    properties = definition["data_schema"]["properties"]
    assert next(iter(properties)) == "project_name" and "name" not in properties
    assert record(definition, "project_name") == {"status": "matched", "source": "unique_alias",
                                                 "standard_key": "name", "reason": ""}
    assert definition["field_matching"]["matcher_version"] == "template-matcher-v3"


def test_chinese_name_only_field_inherits_by_name():
    _, definition = compile_fields(["项目名称"])
    node = definition["data_schema"]["properties"]["项目名称"]
    assert node["description"] == "原文中的正式名称，不输出简称"
    assert record(definition, "项目名称") == {"status": "matched", "source": "unique_alias",
                                             "standard_key": "name", "reason": ""}


@pytest.mark.parametrize("label", ["受理号", "受理号：", "受 理 号", "ＮＭＰＡ　ＮＵＭＢＥＲ"])
def test_different_key_with_alias_match_normalizes_the_label(label):
    _, definition = compile_fields([{"key": "acceptance_no", "label": label, "type": "string"}])
    assert record(definition, "acceptance_no") == {"status": "matched", "source": "unique_alias",
                                                   "standard_key": "nmpa_acceptance_no", "reason": ""}
    assert definition["data_schema"]["properties"]["acceptance_no"]["description"] == "NMPA 受理号原文"


def test_same_key_label_equal_to_alias_counts_as_compatible():
    assert not labels_compatible("试验简称", "项目名称")
    _, definition = compile_fields([{"key": "name", "label": "试验简称", "type": "string"}])
    assert record(definition, "name") == {"status": "matched", "source": "exact_key", "standard_key": "name",
                                          "reason": ""}
    assert definition["data_schema"]["properties"]["name"]["description"] == "原文中的正式名称，不输出简称"


def test_similar_name_with_different_key_is_still_new_field():
    _, definition = compile_fields([{"key": "project_name_short", "label": "项目名称简称", "type": "string"}])
    assert record(definition, "project_name_short") == {"status": "free", "source": "none", "standard_key": None,
                                                        "reason": "new_field"}
    assert definition["data_schema"]["properties"]["project_name_short"]["description"] == "项目名称简称"


def test_duplicate_template_labels_make_name_match_ambiguous():
    rev = revision()
    rev["definition"]["data_schema"]["properties"]["alias_name"] = {"type": "string", "description": "重复字段说明"}
    rev["definition"]["ui"]["/properties/alias_name"] = {"label": "项目名称"}
    _, definition = compile_fields([{"key": "title", "label": "项目名称", "type": "string"}], rev)
    assert record(definition, "title") == {"status": "free", "source": "none", "standard_key": None,
                                           "reason": "new_field"}
    assert definition["data_schema"]["properties"]["title"]["description"] == "项目名称"


def test_different_key_same_name_type_conflict_is_recorded():
    fields, definition = compile_fields([{"key": "project_name", "label": "项目名称", "type": "number"}])
    assert record(definition, "project_name") == {"status": "free", "source": "none", "standard_key": "name",
                                                  "reason": "type_conflict"}
    rows = library_rows(definition["field_matching"], fields, definition["data_schema"]["properties"])
    assert [(row["path"], row["reason"]) for row in rows] == [("/properties/project_name", "type_conflict")]
    assert definition["data_schema"]["properties"]["project_name"]["description"] == "项目名称"


def test_explicit_missing_standard_key_does_not_fall_back_to_name():
    _, definition = compile_fields([{"key": "local", "label": "项目名称", "type": "string",
                                     "standard_key": "missing"}])
    assert record(definition, "local") == {"status": "free", "source": "none", "standard_key": None,
                                           "reason": "unknown_standard"}


def test_nested_child_with_different_key_same_name_inherits():
    _, definition = compile_fields([{"key": "products", "label": "对照产品", "type": "product[]", "itemFields": [
        {"key": "product_name", "label": "名称", "type": "string"},
        {"key": "maker", "label": "生产厂家", "type": "string"}]}])
    children = definition["data_schema"]["properties"]["products"]["items"]["properties"]
    assert children["product_name"]["description"] == "原文有依据的产品名称。"
    assert children["maker"]["description"] == "生产厂家"
    audit = definition["field_matching"]["fields"]
    assert audit["/properties/products/items/properties/product_name"] == {
        "status": "matched", "source": "parent", "standard_key": "name", "reason": ""}


def test_object_list_matched_by_name_records_new_child_under_caller_path():
    fields, definition = compile_fields([{"key": "control_products", "label": "对照产品", "type": "product[]",
                                          "itemFields": [
        {"key": "product_name", "label": "名称", "type": "string"},
        {"key": "maker", "label": "生产厂家", "type": "string"}]}])
    node = definition["data_schema"]["properties"]["control_products"]
    assert node["description"].startswith("逐行抽取对照产品")
    children = node["items"]["properties"]
    assert children["product_name"]["description"] == "原文有依据的产品名称。"
    assert children["maker"]["description"] == "生产厂家"
    audit = definition["field_matching"]["fields"]
    assert audit["/properties/control_products"]["source"] == "unique_alias"
    assert audit["/properties/control_products"]["standard_key"] == "products"
    assert audit["/properties/control_products/items/properties/product_name"]["source"] == "parent"
    rows = library_rows(definition["field_matching"], fields, definition["data_schema"]["properties"])
    assert [(row["path"], row["reason"], row["label"]) for row in rows] == [
        ("/properties/control_products/items/properties/maker", "new_field", "生产厂家")]


def test_nullable_caller_field_matches_non_nullable_template_and_is_not_template_knowledge():
    fields, definition = compile_fields([
        {"key": "name", "label": "项目名称", "type": "string", "nullable": True},
        {"key": "memo", "label": "备注", "type": "string", "nullable": True},
        {"key": "tag", "label": "标记", "type": "enum", "options": ["A", "B"], "nullable": True},
    ])
    node = definition["data_schema"]["properties"]["name"]
    assert node["type"] == ["string", "null"]
    assert node["description"] == "原文中的正式名称，不输出简称"
    assert record(definition, "name")["status"] == "matched"
    rows = {row["path"]: row for row in library_rows(definition["field_matching"], fields,
                                                     definition["data_schema"]["properties"])}
    assert rows["/properties/memo"]["node"] == {"type": "string", "description": "备注"}
    assert rows["/properties/memo"]["shape_sha256"] == fingerprint({"type": "string"})
    assert "nullable" not in rows["/properties/tag"]["node"]
    assert rows["/properties/tag"]["node"]["enum"] == ["A", "B"]
    assert not check_schema(definition["data_schema"])



def test_template_fields_missing_from_the_declaration_are_added_unchanged_after_the_callers():
    rev = revision()
    before = json.dumps(rev, ensure_ascii=False)
    fields, definition = compile_fields([{"key": "院内编号"}, {"key": "start", "label": "开始日期", "type": "date",
                                                               "format": "yyyy-MM-dd"}], rev)
    template = rev["definition"]["data_schema"]["properties"]
    properties = definition["data_schema"]["properties"]
    assert list(properties) == ["院内编号", "start", "name", "scope", "blind", "plain", "products", "nmpa_acceptance_no"]
    for key in ("name", "scope", "blind", "plain", "products", "nmpa_acceptance_no"):
        assert properties[key] == template[key] and properties[key] is not template[key]
        assert record(definition, key) == {"status": "added", "source": "template", "standard_key": key,
                                           "reason": "template_only"}
    # 整体带入的对象数组只记父字段；补进来的字段不是调用方的新字段，不进字段库
    assert not [path for path in definition["field_matching"]["fields"] if "/items/" in path]
    assert [row["path"] for row in library_rows(definition["field_matching"], fields, properties)] == [
        "/properties/院内编号"]
    assert json.dumps(rev, ensure_ascii=False) == before
    assert not check_schema(definition["data_schema"])


@pytest.mark.parametrize("entry,template_key,added", [
    # 键不同但是同一字段：模板那一份不再另抽
    ({"key": "slh", "label": "受理号", "type": "string"}, "nmpa_acceptance_no", False),
    ({"key": "mf", "label": "盲法", "type": "enum", "options": ["开放", "双盲"]}, "blind", False),
    ({"key": "full_name", "label": "全称", "type": "string", "standard_key": "name", "description": "只取简称"},
     "name", False),
    # 同名但写法不同，或调用方没有指明对应哪个模板字段：两份都抽
    ({"key": "project_name", "label": "项目名称", "type": "number"}, "name", True),
    ({"key": "project_name", "label": "项目名称", "type": "string", "description": "只取简称"}, "name", True),
])
def test_template_field_is_added_unless_a_differently_keyed_field_stands_for_it(entry, template_key, added):
    _, definition = compile_fields([entry])
    properties = definition["data_schema"]["properties"]
    assert entry["key"] in properties
    assert (template_key in properties) is added


def test_same_key_with_another_type_stays_the_callers_only():
    _, definition = compile_fields([{"key": "start", "label": "计划开始日期", "type": "string"}])
    assert definition["data_schema"]["properties"]["start"] == {"type": "string", "description": "计划开始日期"}
    assert record(definition, "start")["reason"] == "type_conflict"


def test_object_rows_gain_missing_template_children_only_when_the_parent_inherits():
    children = [{"key": "maker", "label": "生产厂家", "type": "string"}]
    _, definition = compile_fields([{"key": "products", "label": "对照产品", "type": "product[]", "itemFields": children}])
    items = definition["data_schema"]["properties"]["products"]["items"]
    assert list(items["properties"]) == ["maker", "name", "form"] and "required" not in items
    assert record(definition, "products/items/properties/form") == {
        "status": "added", "source": "template", "standard_key": "form", "reason": "template_only"}

    _, definition = compile_fields([{"key": "products", "label": "库存批次", "type": "product[]", "itemFields": children}])
    assert record(definition, "products")["reason"] == "label_conflict"
    assert list(definition["data_schema"]["properties"]["products"]["items"]["properties"]) == ["maker"]


PAGE_CALIBER_DECLARATION = ROOT / "template/OCR训练-基本信息-药物注册类/5-字段声明-药物注册类-页面口径-20261008.json"


@pytest.mark.skipif(not PAGE_CALIBER_DECLARATION.exists(),
                    reason="公司模板目录 template/ 不随社区版出仓")
def test_page_caliber_declaration_against_the_drug_registration_template():
    """线上口径 37 个字段对立项模板：有实质说明、同键同类型的都继承；医院自加字段记入字段库。"""
    seed = json.loads((ROOT / "configurations/seeds/prj-basic-info-drug-registration.json").read_text(encoding="utf-8"))
    declaration = json.loads(PAGE_CALIBER_DECLARATION.read_text(encoding="utf-8"))
    fields = normalize_fields(declaration["fields"] + [{"key": "project_name1234", "label": "院内立项编号"}])
    definition = compile_caller_field_set(json.dumps({"fields": fields}, ensure_ascii=False),
                                          root_instruction=seed["definition"]["root_instruction"],
                                          published_revision={"id": "seed", "definition": seed["definition"]},
                                          match_template=True)
    audit = definition["field_matching"]["fields"]
    matched = sorted(p.rsplit("/", 1)[1] for p, r in audit.items() if p.count("/") == 2 and r["status"] == "matched")
    assert len(matched) == 28
    # 声明用的是旧的 20 项适应症清单：选项不同也继承说明，结果仍按调用方自己的选项
    assert {"indication", "human_resource_review"} <= set(matched)
    assert len(definition["data_schema"]["properties"]["indication"]["enum"]) == 20
    assert {"nmpa_date", "planned_start_date", "protocol_version", "secondary_endpoint", "study_group",
            "control_products", "combination_products", "planned_center_count"} <= set(matched)
    # 键和名称都与模板不同，靠模板里登记的别名配上
    assert audit["/properties/nmpa_accept_no"]["standard_key"] == "nmpa_acceptance_no"
    assert audit["/properties/nmpa_approval_no"]["standard_key"] == "nmpa_document_no"
    rows = library_rows(definition["field_matching"], fields, definition["data_schema"]["properties"])
    assert {row["path"] for row in rows if row["reason"] == "new_field"} == {"/properties/project_name1234"}
    # 模板的每个字段都在结果里：要么由声明里的字段代表，要么补进来
    represented = {r["standard_key"] for p, r in audit.items() if p.count("/") == 2}
    assert represented >= set(seed["definition"]["data_schema"]["properties"])
    assert {"trial_type", "registration_type"} <= {
        r["standard_key"] for p, r in audit.items() if p.count("/") == 2 and r["status"] == "added"}
    assert not check_schema(definition["data_schema"])
