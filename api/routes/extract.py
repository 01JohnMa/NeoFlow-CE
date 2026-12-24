"""Extract 能力内部入口：按已发布配置建任务，读结果与字段来源。

直连提交的受理（按次覆盖、按名称登记、上传、事务受理、幂等键）在
api/application/extract_admission.py，公共 v1 直接调用它，不再经过本模块。
"""

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from api.application.extract_admission import root_instruction_of
from api.dependencies.auth import (
    CurrentUser,
    get_current_user,
)
from api.exceptions import AuthorizationError
from services.jobs import create_job, get_job
from services.public_v1_read_model import can_access_job
from api.routes.documents.query import _check_document_access
from services.configuration_service import configuration_service

from services.extract_service import (
    ExtractFailure,
    _block_body,
    build_execution_spec,
    published_parse_profile_spec,
    resolve_extract_spec,
)
from services.result_service import result_service
from services.extract_result_view import resolve_result_view
from services.evidence_grounding import ground_evidence
from services.grounding_render import GroundingRenderError, render_highlighted_page
from services.supabase_service import supabase_service

router = APIRouter(tags=["抽取能力"])

EXTRACT_SAMPLE_KEY = "extract"


class CreateExtractRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template_code: str = Field(min_length=1, max_length=50)
    document_ids: List[str] = Field(min_length=1)


async def _load_definition_and_spec(
    configuration: Dict[str, Any],
) -> tuple[Optional[str], Dict[str, Any]]:
    """返回 (revision_id, execution_spec)；两者按配置状态二选一。

    快照原样保留 target/data_schema 的取值与存在性，非法显式值在这里被
    resolve_extract_spec 拒绝（422、零 Job）；不支持 fields 回退。
    """
    if configuration.get("status") == "published":
        revision_id = configuration.get("current_revision_id")
        revision = await configuration_service.get_revision(str(revision_id or ""))
        if not revision:
            raise HTTPException(status_code=409, detail="配置没有可用的已发布修订")
        spec = build_execution_spec(revision.get("definition") or {})
        resolve_extract_spec({"execution_spec": spec})
        return revision["id"], spec

    draft_definition = configuration.get("draft_definition") or {}
    spec = build_execution_spec(draft_definition)
    root_instruction = root_instruction_of(draft_definition)
    if root_instruction:
        schema = spec["effective_params"].get("data_schema")
        if isinstance(schema, dict):
            schema["description"] = root_instruction
    resolve_extract_spec({"execution_spec": spec})
    return None, spec


@router.post("/extract/jobs", status_code=201, include_in_schema=False)
async def create_extract_jobs(
    request: CreateExtractRequest,
    user: CurrentUser = Depends(get_current_user),
):
    if not user.tenant_id:
        raise AuthorizationError("请求没有有效的租户范围")
    configuration = await configuration_service.get_published_extract_configuration_by_code(
        user.tenant_id, request.template_code.strip()
    )
    if not configuration:
        raise HTTPException(status_code=404, detail="抽取配置不存在")
    if not user.can_access_tenant(configuration["tenant_id"]):
        raise AuthorizationError("无权使用该 Configuration")
    if configuration.get("type") != "extract":
        raise HTTPException(status_code=409, detail="该配置不是 Extract 类型")
    if configuration.get("status") == "archived":
        raise HTTPException(status_code=409, detail="配置已归档，不能创建新任务")

    document_ids = sorted({str(item).strip() for item in request.document_ids if str(item).strip()})
    if not document_ids:
        raise HTTPException(status_code=422, detail="至少需要一个文档")
    if len(document_ids) > 1:
        raise HTTPException(
            status_code=422,
            detail="每个抽取任务仅接受一个文档；多文档批量暂未开放。"
                   "同一材料的多个文件请在一次上传中提交（自动拼装）",
        )

    for document_id in document_ids:
        document = await supabase_service.get_document(document_id)
        if not document or document.get("tenant_id") != configuration["tenant_id"]:
            raise HTTPException(status_code=404, detail=f"文档不存在: {document_id}")
        if not user.is_tenant_admin() and document.get("user_id") != user.user_id:
            raise HTTPException(status_code=404, detail=f"文档不存在: {document_id}")

    try:
        revision_id, spec = await _load_definition_and_spec(configuration)
    except ExtractFailure as exc:
        status = 422 if exc.reason in ("schema_invalid", "schema_missing", "target_not_supported") else 409
        raise HTTPException(status_code=status, detail=f"{exc.reason}: {exc.message}")

    job_id = await create_job(
        created_by=user.user_id,
        related_document_ids=[document_ids[0]],
        tenant_id=configuration["tenant_id"],
        configuration_revision_id=revision_id,
        execution_spec=published_parse_profile_spec(revision_id, spec) if revision_id else spec,
    )

    return {
        "success": True,
        "data": {
            "job_ids": [job_id],
            "template_code": request.template_code.strip(),
            "revision_id": revision_id,
            "mode": "published" if revision_id else "draft",
        },
    }


async def _result_response(row: Dict[str, Any], job: Optional[Dict[str, Any]], user: CurrentUser):
    try:
        if not job or not await can_access_job(job, user):
            view = {"status": "unavailable", "reason": "job_unavailable"}
        else:
            view = await resolve_result_view(job, row, configuration_service.get_revision)
    except Exception:
        view = {"status": "unavailable", "reason": "view_load_failed"}
    return {
        "success": True,
        "result_id": row.get("id"),
        "job_id": row.get("job_id"),
        "config_revision_id": row.get("config_revision_id"),
        "data": row.get("data"),
        "engine": row.get("engine"),
        "view": view,
    }


@router.get("/documents/{document_id}/extract-result")
async def get_document_extract_result(
    document_id: str,
    user: CurrentUser = Depends(get_current_user),
):
    document = await supabase_service.get_document(document_id)
    if not document:
        raise HTTPException(status_code=404, detail="文档不存在")
    _check_document_access(document, user, document_id)

    rows = await result_service.list_results(
        document_id=document_id,
        tenant_id=document.get("tenant_id"),
        sample_key=EXTRACT_SAMPLE_KEY,
        limit=1,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="抽取结果不存在")
    row = rows[0]
    try:
        job = await get_job(str(row.get("job_id") or ""))
    except Exception:
        job = None
    return await _result_response(row, job, user)


def _grounding_unavailable(job_id: str, reason: str) -> Dict[str, Any]:
    return {"success": True, "job_id": job_id, "grounding": {"status": "unavailable", "reason": reason}}


async def _load_job_grounding(job_id: str, user: CurrentUser) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """(job, response) for the formal extract result's grounding; raises 404 like extract-result."""
    job = await get_job(job_id)
    if not job or not await can_access_job(job, user):
        raise HTTPException(status_code=404, detail="任务不存在")
    rows = await result_service.list_results(
        job_id=job_id,
        tenant_id=job.get("tenant_id"),
        sample_key=EXTRACT_SAMPLE_KEY,
        limit=1,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="该任务没有正式抽取结果")
    row = rows[0]
    engine = row.get("engine") if isinstance(row.get("engine"), dict) else {}
    evidence = engine.get("evidence_by_path")
    if not isinstance(evidence, dict) or not evidence:
        return job, _grounding_unavailable(
            job_id, "evidence_dropped" if engine.get("evidence_dropped") else "no_evidence")
    parse_result_id = job.get("parse_result_id")
    if not parse_result_id:
        return job, _grounding_unavailable(job_id, "parse_binding_missing")
    parse_row = await result_service.get_result(str(parse_result_id))
    if (
        not parse_row
        or parse_row.get("sample_key") != "parse"
        or str(parse_row.get("job_id") or "") != str(job.get("job_id") or "")
        or str(parse_row.get("tenant_id") or "") != str(job.get("tenant_id") or "")
    ):
        return job, _grounding_unavailable(job_id, "parse_binding_invalid")
    parse_data = parse_row.get("data") if isinstance(parse_row.get("data"), dict) else {}
    grounding = ground_evidence(evidence, parse_data, block_body=_block_body, data=row.get("data"))
    return job, {
        "success": True,
        "job_id": job_id,
        "result_id": row.get("id"),
        "parse_result_id": str(parse_result_id),
        "grounding": {"status": "available", **grounding},
    }


@router.get("/jobs/{job_id}/extract-grounding")
async def get_job_extract_grounding(
    job_id: str,
    user: CurrentUser = Depends(get_current_user),
):
    """把正式抽取结果的字段来源映射到页面坐标（读时计算，不改已存结果）。

    来源取自 ``engine.evidence_by_path``，坐标取自该任务绑定的 ParseResult
    （``job.parse_result_id``，绑定行须属于同一任务与租户）。坐标是页面比例
    ``[x0, y0, x1, y1]``，块级精度；字符区间给出块内被引用的原文。
    """
    _, response = await _load_job_grounding(job_id, user)
    return response


@router.get("/jobs/{job_id}/extract-grounding/pages/{page_no}")
async def get_job_extract_grounding_page(
    job_id: str,
    page_no: int,
    path: Optional[str] = None,
    user: CurrentUser = Depends(get_current_user),
):
    """渲染一页原件并画出来源框（PNG）。``path`` 给定时只画该字段（JSON Pointer，
    含其子路径）的取值依据；省略时画这一页上所有已支持字段的依据。"""
    job, response = await _load_job_grounding(job_id, user)
    grounding = response["grounding"]
    if grounding.get("status") != "available":
        raise HTTPException(status_code=409, detail=f"来源定位不可用: {grounding.get('reason')}")
    if page_no < 1:
        raise HTTPException(status_code=422, detail="页号从 1 开始")
    boxes = []
    for field_path, field in grounding["fields"].items():
        if path is not None and not (field_path == path or field_path.startswith(path.rstrip("/") + "/")):
            continue
        if path is None and field.get("state") != "supported":
            continue
        for ref in field.get("supports") or []:
            if ref.get("page_no") == page_no and ref.get("bbox"):
                boxes.append(ref["bbox"])
    document_ids = [str(item) for item in (job.get("document_ids") or []) if item]
    document = await supabase_service.get_document(document_ids[0]) if len(document_ids) == 1 else None
    if not document or not document.get("file_path"):
        raise HTTPException(status_code=404, detail="原件不存在")
    try:
        png = await run_in_threadpool(render_highlighted_page, document["file_path"], page_no, boxes)
    except GroundingRenderError as exc:
        status = 404 if exc.code in {"source_file_missing", "page_out_of_range"} else 409
        raise HTTPException(status_code=status, detail=f"无法渲染该页: {exc.code}") from exc
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "private, max-age=300"})


@router.get("/jobs/{job_id}/extract-result")
async def get_job_extract_result(
    job_id: str,
    user: CurrentUser = Depends(get_current_user),
):
    """前端内部读取指定抽取任务的正式结果。"""
    job = await get_job(job_id)
    if not job or not await can_access_job(job, user):
        raise HTTPException(status_code=404, detail="任务不存在")
    rows = await result_service.list_results(
        job_id=job_id,
        tenant_id=job.get("tenant_id"),
        sample_key=EXTRACT_SAMPLE_KEY,
        limit=1,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="该任务没有正式抽取结果")
    return await _result_response(rows[0], job, user)
