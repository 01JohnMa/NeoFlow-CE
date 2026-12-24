"""Job 与 Result API - 创建任务、查询状态、读取结果。

Job 固定创建时选定的 Configuration Revision；执行统一由 JobRunner seam 完成。
租户隔离在应用层校验（API 使用 service_role 客户端，RLS 作为数据库层兜底）。
"""

import os
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field, StrictInt

from api.public_schemas import PUBLIC_ERROR_RESPONSES
from api.dependencies.auth import (
    CurrentUser,
    get_current_user,
    require_platform_or_user_scope,
)
from api.exceptions import AuthorizationError
from services.jobs import create_job, get_job, list_jobs
from services.configuration_service import configuration_service
from services.extract_service import render_page_source
from services.parse_request_service import ParseRequestError, normalize_target_pages
from services.public_v1_read_model import (
    SORTING_CAPABILITIES,
    can_access_document,
    can_access_job,
    job_capability,
    normalize_usage,
    sorting_result_row,
)
from services.result_service import PARSE_SAMPLE_KEY, result_service
from services.segment_documents import SegmentCutError, create_segment_documents
from services.supabase_service import supabase_service

router = APIRouter(tags=["任务与结果"])

class CreateJobRequest(BaseModel):

    configuration_revision_id: str
    document_ids: List[str] = Field(default_factory=list)


async def _load_pinned_configuration(
    revision_id: str,
    user: CurrentUser,
) -> Dict[str, Any]:
    revision = await configuration_service.get_revision(revision_id)
    if not revision:
        raise HTTPException(status_code=404, detail="Configuration Revision 不存在")

    configuration = await configuration_service.get_configuration(
        revision["configuration_id"]
    )
    if not configuration:
        raise HTTPException(status_code=404, detail="Configuration 不存在")

    if not user.can_access_tenant(configuration["tenant_id"]):
        raise AuthorizationError("无权使用该 Configuration")
    if configuration.get("status") == "archived":
        raise HTTPException(status_code=409, detail="配置已归档，不能创建新任务")

    if configuration.get("type") == "extract":
        raise HTTPException(
            status_code=409,
            detail="Extract 任务请使用 POST /api/extract/jobs（带 schema 校验与权限检查）",
        )

    if configuration.get("type") == "review":
        raise HTTPException(status_code=409, detail="审核任务请使用 POST /api/v1/review-jobs")
    if configuration.get("type") in SORTING_CAPABILITIES:
        # 分类和拆分的执行只读受理时冻结的 execution_spec，从这里建的任务没有它。
        raise HTTPException(
            status_code=409,
            detail="分类和拆分任务请使用 POST /api/v1/classify-jobs 或 /api/v1/split-jobs",
        )

    from services.job_runner import job_runner

    if configuration.get("type") not in job_runner.handlers:
        raise HTTPException(
            status_code=409,
            detail=f"配置类型 {configuration.get('type')} 尚未实现，无法创建任务",
        )

    return configuration


@router.post("/jobs", status_code=201)
async def create_job_endpoint(
    request: CreateJobRequest,
    user: CurrentUser = Depends(get_current_user),
):
    configuration = await _load_pinned_configuration(
        request.configuration_revision_id, user
    )

    for document_id in request.document_ids:
        document = await supabase_service.get_document(document_id)
        if not document or document.get("tenant_id") != configuration["tenant_id"]:
            raise HTTPException(status_code=404, detail=f"文档不存在: {document_id}")

    runtime_metadata = {}
    if configuration.get("type") == "extract":
        from services.extract_service import build_execution_spec, published_parse_profile_spec
        pinned_revision = await configuration_service.get_revision(request.configuration_revision_id)
        profile_spec = published_parse_profile_spec(request.configuration_revision_id,
            build_execution_spec((pinned_revision or {}).get("definition") or {}))
        if profile_spec is not None:
            runtime_metadata["execution_spec"] = profile_spec
    job_id = await create_job(
        created_by=user.user_id,
        related_document_ids=request.document_ids,
        tenant_id=configuration["tenant_id"],
        configuration_revision_id=request.configuration_revision_id,
        **runtime_metadata,
    )
    job = await get_job(job_id)
    return {"success": True, "data": job}


@router.get("/jobs")
async def list_jobs_endpoint(
    document_id: Optional[str] = None,
    configuration_revision_id: Optional[str] = None,
    created_by: Optional[str] = None,
    capability: Optional[str] = Query(None, description="按执行能力过滤，如 extract"),
    limit: int = 50,
    status: Optional[Literal["queued", "pending", "processing", "completed", "failed"]] = None,
    created_from: Optional[datetime] = Query(None, description="创建时间下限（含），ISO 8601"),
    offset: int = Query(0, ge=0),
    user: CurrentUser = Depends(get_current_user),
):
    """列出 Job（新→旧）。

    - super_admin：可跨租户，可选 tenant 过滤
    - 租户管理员：本租户全部
    - 普通成员：强制只看自己发起的 Job
    - capability=extract：草稿快照 + Extract 配置的 Revision 均命中
    """
    if user.is_super_admin():
        tenant_id = None
        effective_created_by = created_by
    else:
        if not user.tenant_id:
            return {"success": True, "data": [], "total": 0}
        tenant_id = user.tenant_id
        effective_created_by = created_by
        if not user.is_tenant_admin():
            effective_created_by = user.user_id

    capability_revision_ids: Optional[List[str]] = None
    if capability == "extract":
        capability_revision_ids = await _extract_revision_ids(tenant_id)

    jobs, total = await list_jobs(
        tenant_id=tenant_id,
        document_id=document_id,
        configuration_revision_id=configuration_revision_id,
        created_by=effective_created_by,
        capability=capability,
        capability_revision_ids=capability_revision_ids,
        status=status,
        created_from=created_from,
        limit=max(1, min(limit, 100)),
        offset=offset,
    )
    return {"success": True, "data": jobs, "total": total}


async def _extract_revision_ids(tenant_id: Optional[str]) -> List[str]:
    configurations = await configuration_service.list_configurations(
        tenant_id=tenant_id,
        type="extract",
    )
    configuration_ids = [
        str(item["id"]) for item in configurations if item.get("id")
    ]
    return await configuration_service.list_revision_ids(configuration_ids)


@router.get("/jobs/{job_id}", include_in_schema=False)
async def get_job_status(
    job_id: str = Path(..., description="任务 ID"),
    user: CurrentUser = Depends(get_current_user),
):
    """控制台查询单个 Job：任务详情页与解析/抽取能力页轮询用。

    a38b40d 删掉公开的 ``GET /api/jobs/{job_id}`` 时，控制台仍按此路径轮询，
    结果页面一直等不到完成。这里只为登录用户恢复，不进 openapi 冻结契约；
    平台调用方走 ``/api/v1/parse-jobs/{id}`` 与 ``/api/v1/extract-jobs/{id}``。
    """
    job = await get_job(job_id)
    if not job or not await can_access_job(job, user):
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


async def _load_sorting_job(job_id: str, user: CurrentUser) -> Dict[str, Any]:
    job = await get_job(job_id)
    if not job or not await can_access_job(job, user):
        raise HTTPException(status_code=404, detail="任务不存在")
    if job_capability(job) not in SORTING_CAPABILITIES:
        raise HTTPException(status_code=404, detail="不是分类或拆分任务")
    return job


def _is_pdf(document: Optional[Dict[str, Any]]) -> bool:
    return str((document or {}).get("file_path") or "").lower().endswith(".pdf")


@router.get("/jobs/{job_id}/sorting-result", include_in_schema=False)
async def get_sorting_result(
    job_id: str = Path(..., description="任务 ID"),
    user: CurrentUser = Depends(get_current_user),
):
    """控制台读取分类或拆分结果和任务冻结的规则；不受公共接口的 7 天可查询期限制。"""
    job = await _load_sorting_job(job_id, user)
    row = await sorting_result_row(job_id, job.get("tenant_id"))
    if not row:
        raise HTTPException(status_code=404, detail="结果不存在")
    spec = job["execution_spec"]
    document_id = (job.get("document_ids") or [None])[0]
    return {
        "success": True,
        "data": {
            "job_id": job_id,
            "document_id": document_id,
            # 只有 PDF 原件能把段存成文档（见 create_split_documents）
            "savable": _is_pdf(await supabase_service.get_document(str(document_id))),
            "capability": spec["capability"],
            "result": row.get("data"),
            "rules": (spec.get("effective_params") or {}).get("rules"),
            "template": spec.get("template"),
            "usage": normalize_usage(job.get("usage") or (row.get("engine") or {}).get("usage")),
        },
    }


class SplitDocumentsRequest(BaseModel):
    segments: Optional[List[StrictInt]] = None


@router.post("/jobs/{job_id}/split-documents", status_code=201, include_in_schema=False)
async def create_split_documents(
    request: SplitDocumentsRequest,
    job_id: str = Path(..., description="任务 ID"),
    user: CurrentUser = Depends(get_current_user),
):
    """把拆分出的段按页存成新文档；segments 是 result.segments 的下标，null 表示全部。"""
    job = await _load_sorting_job(job_id, user)
    if job_capability(job) != "split":
        raise HTTPException(status_code=404, detail="不是拆分任务")
    row = await sorting_result_row(job_id, job.get("tenant_id")) if job.get("status") == "completed" else None
    if not row:
        raise HTTPException(status_code=409, detail="拆分任务还没有成功完成")

    segments = (row.get("data") or {}).get("segments") or []
    indexes = list(range(len(segments))) if request.segments is None else request.segments
    if not indexes or len(set(indexes)) != len(indexes) or any(not 0 <= i < len(segments) for i in indexes):
        raise HTTPException(status_code=422, detail="segments 必须是不重复的段序号，且在拆分结果范围内")

    document_ids = job.get("document_ids") or []
    document = await supabase_service.get_document(str(document_ids[0])) if document_ids else None
    if not document or not can_access_document(document, user):
        raise HTTPException(status_code=404, detail="文档不存在")
    if not _is_pdf(document):
        raise HTTPException(status_code=409, detail="只有 PDF 能按页存成单独的文件")
    if not os.path.isfile(document["file_path"]):
        raise HTTPException(status_code=404, detail="原件不存在")
    try:
        documents = await create_segment_documents(document, [(i, segments[i]) for i in indexes])
    except SegmentCutError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"success": True, "data": {"documents": documents}}


@router.get(
    "/jobs/{job_id}/parse-result",
    responses=PUBLIC_ERROR_RESPONSES,
    operation_id="get_parse_result",
    summary="获取完整解析结果",
)
async def get_job_parse_result(
    job_id: str = Path(..., description="任务 ID（提交时返回的 job_id）"),
    user: CurrentUser = Depends(require_platform_or_user_scope("results.read")),
):
    """完整解析结果（页/块结构、坐标、整文档 markdown），体积大；只需要文本时请用 get_parse_text。"""
    parse_row = await _load_parse_row(job_id, user)
    return {
        "success": True,
        "result_id": parse_row.get("id"),
        "data": parse_row.get("data") or {},
    }


@router.get(
    "/jobs/{job_id}/parse-result/text",
    responses=PUBLIC_ERROR_RESPONSES,
    operation_id="get_parse_text",
    summary="按页读取解析文本",
)
async def get_job_parse_text(
    job_id: str = Path(..., description="任务 ID（提交时返回的 job_id）"),
    pages: Optional[str] = Query(
        None, max_length=200, description="页码范围（1 起），如 1-10 或 1,3,5-8；不传返回全部页"
    ),
    user: CurrentUser = Depends(require_platform_or_user_scope("results.read")),
):
    """按页读取解析结果文本：每块一行、行首为块 id，表格已转为文本，不含坐标。

    长文档先用 pages=1 取得 page_count，再按段（如 1-10）读取，不要一次读取全文。
    """
    try:
        selected = normalize_target_pages(pages)
    except ParseRequestError as exc:
        raise HTTPException(status_code=422, detail=exc.message)

    parse_row = await _load_parse_row(job_id, user)
    return {"success": True, "data": _parse_text_view(parse_row, selected)}


def _parse_text_view(parse_row: Dict[str, Any], selected: Optional[List[int]]) -> Dict[str, Any]:
    all_pages = (parse_row.get("data") or {}).get("pages") or []
    wanted = set(selected) if selected else None
    return {
        "page_count": len(all_pages),
        "pages": [
            {"page_no": page.get("page_no"), "text": render_page_source(page)}
            for page in all_pages
            if wanted is None or page.get("page_no") in wanted
        ],
    }


async def _load_parse_row(job_id: str, user: CurrentUser) -> Dict[str, Any]:
    job = await get_job(job_id)
    if not job or not await can_access_job(job, user):
        raise HTTPException(status_code=404, detail="任务不存在")

    results = await result_service.list_results(
        job_id=job_id,
        tenant_id=job.get("tenant_id"),
        sample_key=PARSE_SAMPLE_KEY,
        limit=50,
    )
    parse_row = next(
        (row for row in results if row.get("sample_key") == PARSE_SAMPLE_KEY),
        None,
    )
    if parse_row and str(parse_row.get("job_id") or "") != str(job_id):
        parse_row = None
    if not parse_row:
        raise HTTPException(status_code=404, detail="解析结果不存在")

    if parse_row.get("document_id"):
        document = await supabase_service.get_document(str(parse_row["document_id"]))
        if not document or not can_access_document(document, user):
            raise HTTPException(status_code=404, detail="解析结果不存在")
    elif not user.is_tenant_admin():
        raise HTTPException(status_code=404, detail="解析结果不存在")
    return parse_row

