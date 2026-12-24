"""The publication artifact must describe the same API as the shipped app."""

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from api.main import app


def test_frozen_openapi_matches_shipped_application():
    frozen = json.loads((Path(__file__).resolve().parents[2] / "openapi.json").read_text())
    assert frozen == app.openapi()


def test_public_document_operation_ids_are_exactly_the_v1_contract():
    expected = {
        ("/api/v1/parse-jobs", "post"): "create_parse_job",
        ("/api/v1/parse-jobs/{id}", "get"): "get_parse_job",
        ("/api/v1/parse-jobs/{id}/result", "get"): "get_parse_job_result",
        ("/api/v1/parse-jobs/{id}/text", "get"): "get_parse_job_text",
        ("/api/v1/parse-batches", "post"): "create_parse_batch",
        ("/api/v1/parse-batches/{id}", "get"): "get_parse_batch",
        ("/api/v1/extract-jobs", "post"): "create_extract_job",
        ("/api/v1/extract-jobs/{id}", "get"): "get_extract_job",
        ("/api/v1/classify-jobs", "post"): "create_classify_job",
        ("/api/v1/classify-jobs/{id}", "get"): "get_classify_job",
        ("/api/v1/split-jobs", "post"): "create_split_job",
        ("/api/v1/split-jobs/{id}", "get"): "get_split_job",
        ("/api/v1/review-jobs", "post"): "create_review_job",
        ("/api/v1/review-jobs/{id}", "get"): "get_review_job",
        ("/api/v1/compare-jobs", "post"): "create_compare_job",
        ("/api/v1/compare-jobs/{id}", "get"): "get_compare_job",
    }
    paths = app.openapi()["paths"]
    public = {
        (path, method): operation["operationId"]
        for path, item in paths.items()
        for method, operation in item.items()
        if method in {"get", "post", "put", "delete", "patch"}
        and operation.get("x-ai-center-public") is True
    }
    assert public == expected


def test_removed_legacy_routes_are_absent():
    paths = app.openapi()["paths"]
    for path, method in [
        ("/api/parse", "post"),
        ("/api/parse/read", "post"),
        ("/api/parse/requests/{request_id}", "get"),
        ("/api/extract", "post"),
        ("/api/jobs/{job_id}", "get"),
    ]:
        assert method not in paths.get(path, {})


def _v1_operations():
    document = app.openapi()
    for path, item in document["paths"].items():
        for method, operation in item.items():
            if isinstance(operation, dict) and path.startswith("/api/v1/"):
                yield document, path, method, operation


def _resolve(document, schema):
    ref = schema.get("$ref", "")
    return document["components"]["schemas"][ref.rsplit("/", 1)[-1]] if ref else schema


def test_public_operations_describe_every_input_for_callers():
    for document, path, method, operation in _v1_operations():
        where = f"{method.upper()} {path}"
        assert operation.get("summary") and operation.get("description"), where
        for parameter in operation.get("parameters", []):
            if parameter["name"].lower() == "authorization":
                continue
            assert parameter.get("description"), (where, parameter["name"])
        body = operation.get("requestBody")
        if body:
            schema = _resolve(document, body["content"]["multipart/form-data"]["schema"])
            for name, field in schema["properties"].items():
                assert field.get("description"), (where, name)


def test_public_success_responses_show_body_shape_and_example():
    for _, path, method, operation in _v1_operations():
        responses = operation["responses"]
        success = sorted(status for status in responses if status.startswith("2"))
        assert success == (["200", "202"] if method == "post" else ["200"]), (method, path)
        for status in success:
            media = responses[status]["content"]["application/json"]
            assert media["schema"].get("properties") and media.get("example"), (method, path, status)


def test_query_operations_do_not_list_submission_errors():
    for _, path, method, operation in _v1_operations():
        if method == "get":
            assert not {"400", "415"} & set(operation["responses"]), path


def test_public_error_responses_are_problem_details():
    for _, path, method, operation in _v1_operations():
        for status, response in operation["responses"].items():
            if not status.startswith("2"):
                assert list(response["content"]) == ["application/problem+json"], (method, path, status)


def _schema_validator(document, schema):
    from jsonschema import Draft202012Validator
    return Draft202012Validator({**schema, "$defs": document["components"]["schemas"]})


def test_public_success_examples_satisfy_declared_schemas():
    for document, path, method, operation in _v1_operations():
        for status, response in operation["responses"].items():
            if status.startswith("2"):
                media = response["content"]["application/json"]
                errors = [error.message for error in _schema_validator(document, media["schema"]).iter_errors(media["example"])]
                assert not errors, (method, path, status, errors)


def test_parse_result_schema_accepts_stored_pages_without_markdown():
    # 网关按合同校验响应结构；测试服存量结果 markdown 为 null、source 有 unknown。
    document = app.openapi()
    schema = document["paths"]["/api/v1/parse-jobs/{id}/result"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    page = {
        "page_no": 1, "width": 1191, "height": 1684, "coordinate_space": "pixel", "markdown": None,
        "blocks": [{"id": "p1-b1", "type": "text", "bbox": [1, 2, 3, 4], "text": "正文", "table_html": None,
                    "image_path": None, "latex": None, "source": "unknown", "confidence": None, "reading_order": 1}],
    }
    errors = [error.message for error in _schema_validator(document, schema).iter_errors({"page_count": 1, "pages": [page]})]
    assert not errors, errors


def _result_errors(kind, result):
    """网关按合同校验响应，不合规即 502。"""
    document = app.openapi()
    schema = document["paths"][f"/api/v1/{kind}-jobs/{{id}}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    return [error.message for error in _schema_validator(document, schema["properties"]["result"]).iter_errors(result)]


def test_what_the_compare_engine_returns_satisfies_the_declared_schema():
    from services.document_compare import compare_documents
    from services.document_review import ReviewDocument

    def side(document_id, *texts):
        return ReviewDocument(document_id, f"{document_id}.pdf", None, {"pages": [{"page_no": 1, "blocks": [
            {"id": f"b{number}", "type": "text", "text": text, "reading_order": number}
            for number, text in enumerate(texts)]}]})

    result = compare_documents(before=side("a", "总价 100 元，当场付清。", "附件一并生效"),
                               after=side("b", "总价 200 元。当场付清。", "附件一并生效", "本条为新增内容"))
    assert result["changes"] and result["punctuation"]
    assert not _result_errors("compare", result)


def test_what_the_review_engine_returns_satisfies_the_declared_schema():
    from tests.services.test_document_review import Model, check, reply, rules, run

    result = run(Model(reply(
        check(1, "fail", calculations=[{"about": "定金上限", "left": "30,000", "op": "≤", "right": "100,000 × 20%"}]),
        check(2),
        check(3, "not_found", issues=[{"description": "没有写争议解决", "suggestion": "补一条", "evidence": []}]),
        check(4, "not_applicable"),
        check(5, "pass", evidence=[{"block": "p1-b1", "quote": "原文里没有这句话"}]),
    )), rules("定金", "交货", "争议", "进口", "验收")).result
    assert {item["status"] for item in result["checks"]} == {"fail", "pass", "not_found", "not_applicable", "undetermined"}
    assert not _result_errors("review", result)


@pytest.mark.asyncio
async def test_what_the_sorting_engine_returns_satisfies_the_declared_schemas():
    from services.document_sorting import classify_document, split_document
    from tests.services.test_document_sorting import page, pages_reply, parsed, reply, rules

    async def split_answer(messages, call_id):
        return reply(pages_reply(page(1, first=True), page(2, category=0, first=True, confidence="low")))

    split = await split_document(
        parse_data=parsed("发票", "其他"), rules=rules(allow_uncategorized="include"), invoke=split_answer)
    assert [item["category"] for item in split.result["segments"]] == ["发票", None]
    assert not _result_errors("split", split.result)

    async def classify_answer(messages, call_id):
        return reply({"category": 1, "confidence": "high", "reason": "标题写着发票", "pages": [1]})

    classified = await classify_document(
        parse_data=parsed("增值税发票"), rules=rules(max_pages=None), invoke=classify_answer)
    assert classified.result["category"] == "发票"
    assert not _result_errors("classify", classified.result)


def test_terminal_usage_for_stored_jobs_satisfies_declared_schemas():
    # 网关按合同校验响应；058 之前的 Job 没有 usage 列，0.2.3 及以前的 engine 总数可能为 null。
    from api.contract.v1 import job_resource
    from services.public_v1_read_model import usage_from_engine

    document = app.openapi()

    def schema(path):
        return document["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]

    job = {"job_id": "8f14e45f-ceea-4a7c-9b1d-3c2a1b0f9e8d", "status": "completed", "stage": "completed",
           "progress": 100, "created_at": "2026-11-20T01:00:00+00:00", "updated_at": "2026-11-20T01:00:18+00:00",
           "started_at": "2026-11-20T01:00:01+00:00", "finished_at": "2026-11-20T01:00:18+00:00",
           "document_ids": ["5b2c8e4a-1d3f-4e6a-9c7b-2f1e0d9c8b7a"], "error": None, "usage": None}
    legacy_engine = {"usage": {"requests": 2, "input_tokens": None, "output_tokens": None,
                               "calls": [{"unit": "doc", "input_tokens": 10, "output_tokens": 5}]}}
    cases = [
        ("/api/v1/extract-jobs/{id}", job_resource(job, result={"药品名称": "示例"}, usage=usage_from_engine(legacy_engine),
                                                    extra={"template_code": "AUTO_1"})),
        ("/api/v1/extract-jobs/{id}", job_resource({**job, "status": "failed", "stage": "failed", "error": "boom"},
                                                    extra={"template_code": "AUTO_1"})),
        ("/api/v1/parse-jobs/{id}", job_resource(job, extra={"document_id": job["document_ids"][0], "page_count": 1})),
    ]
    for path, body in cases:
        assert body["usage"]["total_tokens"] == body["usage"]["input_tokens"] + body["usage"]["output_tokens"]
        errors = [error.message for error in _schema_validator(document, schema(path)).iter_errors(body)]
        assert not errors, (path, body, errors)
    assert cases[0][1]["usage"] == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "model_requests": 1}


@pytest.mark.asyncio
async def test_extract_evidence_passes_the_gateway_check_for_stored_and_missing_proof(monkeypatch):
    # 网关用 Draft 2020-12 校验器按 200 响应的合同 schema 校验应用返回，不合规即 502。
    from unittest.mock import AsyncMock
    from api.contract.v1 import job_resource
    from services.evidence import compact_task_evidence, verify_task_evidence
    from services.public_v1_read_model import extract_evidence, usage_from_engine
    from services.extract_service import render_document_source_with_blocks
    from services.result_service import result_service

    document = app.openapi()
    schema = document["paths"]["/api/v1/extract-jobs/{id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    Draft202012Validator.check_schema(schema)
    pages = [{"page_no": 1, "blocks": [{"id": "p1-b1", "type": "text", "text": "项目名称：示例研究", "reading_order": 1}]}]
    _, blocks = render_document_source_with_blocks(pages)
    schema_of_run = {"type": "object", "properties": {"项目名称": {"type": "string"}}}
    checked, _ = verify_task_evidence(
        schema_of_run, {"项目名称": "示例研究"},
        {"/项目名称": {"state": "supported", "reason": None, "supports": [{"block_id": "p1-b1", "quote": "示例研究"}], "context": []}},
        blocks, coverage="full",
    )
    checked["/要求"] = {"state": "unresolved", "reason": "insufficient", "supports": [], "context": [], "removed_members": 2}
    stored = compact_task_evidence(checked)
    stored["/旧版本"] = {"blocks": ["p1-b1"], "page": 1, "quote": "旧引擎落的形状"}
    job = {"job_id": "8f14e45f-ceea-4a7c-9b1d-3c2a1b0f9e8d", "tenant_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
           "status": "completed", "stage": "completed", "progress": 100, "created_at": "2026-11-20T01:00:00+00:00",
           "updated_at": "2026-11-20T01:00:18+00:00", "started_at": None, "finished_at": "2026-11-20T01:00:18+00:00",
           "document_ids": ["5b2c8e4a-1d3f-4e6a-9c7b-2f1e0d9c8b7a"], "error": None, "usage": None}
    monkeypatch.setattr(result_service, "list_results", AsyncMock(return_value=[{"data": {"pages": pages}}]))
    for engine in ({"evidence_by_path": stored}, {"evidence_dropped": True}):
        row = {"data": {"项目名称": "示例研究"}, "engine": engine}
        body = job_resource(job, result=row["data"], usage=usage_from_engine(engine), extra={"template_code": "AUTO_1"})
        body["evidence"] = await extract_evidence(job, row)
        errors = [error.message for error in Draft202012Validator(schema).iter_errors(body)]
        assert not errors, (body, errors)
    assert body["evidence"] is None


@pytest.mark.asyncio
async def test_per_page_extract_result_passes_the_gateway_check(monkeypatch):
    # 已发布的逐页模板只传 template_code 时，result 是每页一项的数组，合同必须接得住这个形状。
    from unittest.mock import AsyncMock
    from api.contract.v1 import job_resource
    from services import extract_service
    from services.public_v1_read_model import extract_evidence, usage_from_engine
    from services.result_service import result_service
    from tests.services.test_extract_service import _parse_row, _patch_env
    from tests.services.test_task_extraction_execution import _draft, _full_window, _proof, _task_job

    _full_window(monkeypatch)
    pages = [
        {"page_no": 1, "blocks": [{"id": "p1-b1", "type": "text", "text": "owner Alice", "reading_order": 1}]},
        {"page_no": 2, "blocks": []},
        {"page_no": 3, "blocks": [{"id": "p3-b1", "type": "text", "text": "owner Carol", "reading_order": 1}]},
    ]
    run = _task_job({"type": "object", "properties": {"owner": {"type": "string"}}, "additionalProperties": False})
    run["execution_spec"]["effective_params"]["target"] = "per_page"
    _patch_env(monkeypatch, parse_row=_parse_row({"pages": pages}), llm_responses=[
        _draft({"owner": "Alice"}, {"/owner": _proof("p1-b1", "owner Alice")}),
        _draft({"owner": "Carol"}, {"/owner": _proof("p3-b1", "owner Carol")}),
    ])
    await extract_service.handle_extract_job(run)
    committed = extract_service.commit_extract_job.await_args.kwargs
    assert committed["extract_data"] == [{"owner": "Alice"}, {}, {"owner": "Carol"}]

    job = {"job_id": "8f14e45f-ceea-4a7c-9b1d-3c2a1b0f9e8d", "tenant_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
           "status": "completed", "stage": "completed", "progress": 100, "created_at": "2026-11-20T01:00:00+00:00",
           "updated_at": "2026-11-20T01:00:18+00:00", "started_at": None, "finished_at": "2026-11-20T01:00:18+00:00",
           "document_ids": ["5b2c8e4a-1d3f-4e6a-9c7b-2f1e0d9c8b7a"], "error": None, "usage": None}
    monkeypatch.setattr(result_service, "list_results", AsyncMock(return_value=[{"data": {"pages": pages}}]))
    body = job_resource(job, result=committed["extract_data"], usage=usage_from_engine(committed["engine"]),
                         extra={"template_code": "PER_PAGE"})
    body["evidence"] = await extract_evidence(job, committed)

    schema = app.openapi()["paths"]["/api/v1/extract-jobs/{id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    errors = [error.message for error in Draft202012Validator(schema).iter_errors(body)]
    assert not errors, (body, errors)
    assert body["evidence"]["/0/owner"]["quotes"] == [{"page_no": 1, "block_id": "p1-b1", "text": "owner Alice", "bbox": None}]
    assert body["evidence"]["/1/owner"] == {"state": "unresolved", "reason": "insufficient", "pages": [], "quotes": []}
