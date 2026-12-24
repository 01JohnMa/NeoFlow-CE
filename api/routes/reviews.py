"""控制台的审核和比对接口：读结果、记人工结论、导出批注版、起草清单、内置审核清单。不进公开契约。"""

import os
from typing import Any, Dict, Literal, Optional
from urllib.parse import quote
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Response
from loguru import logger
from openai import OpenAIError
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from api.dependencies.auth import CurrentUser, get_current_user
from services import review_annotation, review_decisions, review_drafting, review_library
from services.base import run_sync
from services.document_review import ReviewDocument, ReviewError
from services.job_runner import _model_invoke
from services.jobs import get_job
from services.public_v1_read_model import (
    can_access_document,
    can_access_job,
    job_capability,
    normalize_usage,
    sorting_result_row,
)
from services.sorting_request_service import SortingRequestError, refuse_relay_mode
from services.supabase_service import supabase_service

router = APIRouter()

MAX_NOTE_CHARS = 2000


class ReviewDecisionRequest(BaseModel):
    status: Literal["pass", "fail", "not_applicable"]
    note: Optional[str] = Field(None, max_length=MAX_NOTE_CHARS)


class ReviewDraftRequest(BaseModel):
    document_id: UUID


async def _load_review(job_id: str, user: CurrentUser, capability: str = "review") -> tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """(任务, 结果行或 None)；看不到或不是这种任务时 404。"""
    job = await get_job(job_id)
    if not job or not await can_access_job(job, user):
        raise HTTPException(status_code=404, detail="任务不存在")
    if job_capability(job) != capability:
        raise HTTPException(status_code=404, detail="任务类型不符")
    row = await sorting_result_row(job_id, job.get("tenant_id")) if job.get("status") == "completed" else None
    return job, row


async def _listed_documents(spec: Dict[str, Any]) -> list[Dict[str, Any]]:
    documents = []
    for item in spec.get("documents") or []:
        document = await supabase_service.get_document(str(item["document_id"])) or {}
        documents.append({
            "document_id": item["document_id"],
            "display_name": document.get("display_name") or document.get("original_file_name")
            or document.get("file_name"),
            "label": item.get("label"),
        })
    return documents


async def _decidable(job_id: str, check_no: int, user: CurrentUser) -> Dict[str, Any]:
    job, row = await _load_review(job_id, user)
    if not row:
        raise HTTPException(status_code=409, detail="审核任务还没有成功完成")
    if not 0 <= check_no < len((row.get("data") or {}).get("checks") or []):
        raise HTTPException(status_code=404, detail="审核点不存在")
    return job


@router.get("/jobs/{job_id}/review-result", include_in_schema=False)
async def get_review_result(
    job_id: str = Path(..., description="任务 ID"),
    user: CurrentUser = Depends(get_current_user),
):
    """审核结果、任务冻结的规则和已记的人工结论；不受公共接口的 7 天可查询期限制。"""
    job, row = await _load_review(job_id, user)
    if not row:
        raise HTTPException(status_code=404, detail="结果不存在")
    spec = job["execution_spec"]
    return {
        "success": True,
        "data": {
            "job_id": job_id,
            "result": row.get("data"),
            "rules": (spec.get("effective_params") or {}).get("rules"),
            "template": spec.get("template"),
            "usage": normalize_usage(job.get("usage") or (row.get("engine") or {}).get("usage")),
            "documents": await _listed_documents(spec),
            "decisions": await review_decisions.list_decisions(job_id),
        },
    }


@router.get("/jobs/{job_id}/compare-result", include_in_schema=False)
async def get_compare_result(
    job_id: str = Path(..., description="任务 ID"),
    user: CurrentUser = Depends(get_current_user),
):
    """比对结果；不受公共接口的 7 天可查询期限制。"""
    job, row = await _load_review(job_id, user, "compare")
    if not row:
        raise HTTPException(status_code=404, detail="结果不存在")
    return {
        "success": True,
        "data": {
            "job_id": job_id,
            "result": row.get("data"),
            "documents": await _listed_documents(job["execution_spec"]),
        },
    }


@router.put("/jobs/{job_id}/review-decisions/{check_no}", include_in_schema=False)
async def put_review_decision(
    request: ReviewDecisionRequest,
    job_id: str = Path(..., description="任务 ID"),
    check_no: int = Path(..., description="审核点序号，从 0 开始"),
    user: CurrentUser = Depends(get_current_user),
):
    job = await _decidable(job_id, check_no, user)
    decision = await review_decisions.save_decision(
        job_id=job_id, check_no=check_no, tenant_id=str(job["tenant_id"]), status=request.status,
        note=(request.note or "").strip() or None, decided_by=user.user_id,
    )
    return {"success": True, "data": decision}


@router.delete("/jobs/{job_id}/review-decisions/{check_no}", include_in_schema=False)
async def delete_review_decision(
    job_id: str = Path(..., description="任务 ID"),
    check_no: int = Path(..., description="审核点序号，从 0 开始"),
    user: CurrentUser = Depends(get_current_user),
):
    await _decidable(job_id, check_no, user)
    await review_decisions.delete_decision(job_id, check_no)
    return {"success": True}


@router.get("/jobs/{job_id}/review-annotated/{document_id}", include_in_schema=False)
async def export_annotated_document(
    job_id: str = Path(..., description="任务 ID"),
    document_id: str = Path(..., description="任务里的文档 ID"),
    user: CurrentUser = Depends(get_current_user),
):
    """把不符合、没提到和无法判断的条目批注到原件上（以人工结论为准）。"""
    job, row = await _load_review(job_id, user)
    if not row:
        raise HTTPException(status_code=404, detail="结果不存在")
    if document_id not in [str(item) for item in job.get("document_ids") or []]:
        raise HTTPException(status_code=404, detail="这个任务里没有这份文档")
    document = await supabase_service.get_document(document_id) or {}
    file_path = document.get("file_path")
    if not file_path or not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="原文件已经不在了，请重新上传后再审核")
    suffix = os.path.splitext(file_path)[1].lower()
    if suffix not in review_annotation.SUPPORTED_SUFFIXES:
        raise HTTPException(status_code=409, detail="只有 PDF 和 Word（.docx）能导出批注版")
    decisions = await review_decisions.list_decisions(job_id)
    try:
        content = await run_in_threadpool(
            review_annotation.annotate, file_path, suffix,
            result=row["data"], decisions=decisions, document_id=document_id)
    except review_annotation.AnnotationError as exc:
        logger.opt(exception=exc.__cause__).warning(f"导出批注版失败: job_id={job_id} {document_id}")
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    name = document.get("original_file_name") or document.get("file_name") or document_id
    filename = f"{os.path.splitext(name)[0]}-审核批注{suffix}"
    return Response(
        content=content,
        media_type="application/pdf" if suffix == ".pdf" else
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename*=utf-8''{quote(filename)}"},
    )


@router.post("/review-drafts", include_in_schema=False)
async def post_review_draft(request: ReviewDraftRequest, user: CurrentUser = Depends(get_current_user)):
    """从一份已解析的制度、范本或检查表起草审核清单；不落库。"""
    try:
        refuse_relay_mode("审核")
    except SortingRequestError as exc:
        raise HTTPException(status_code=503, detail=exc.message) from exc
    document_id = str(request.document_id)
    document = await supabase_service.get_document(document_id)
    if not document or not can_access_document(document, user):
        raise HTTPException(status_code=404, detail="文档不存在")
    parsed = (await run_sync(lambda: supabase_service.client.rpc(
        "latest_complete_parse_result",
        {"p_tenant_id": document["tenant_id"], "p_document_id": document_id},
    ).execute())).data
    if not parsed:
        raise HTTPException(status_code=409, detail="这份文档还没有解析，先解析再起草")
    name = document.get("display_name") or document.get("original_file_name") or document.get("file_name")
    source = ReviewDocument(document_id=document_id, name=str(name or document_id), label=None,
                            parse_data=parsed[0].get("data") or {})
    usage = {"input_tokens": 0, "output_tokens": 0, "model_requests": 0}
    try:
        draft = await review_drafting.draft_checks(
            document=source, invoke=_model_invoke(f"review-draft:{document_id}", usage))
    except ReviewError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except (OpenAIError, httpx.HTTPError, TimeoutError) as exc:
        logger.opt(exception=exc).warning(f"起草审核清单失败: {document_id}")
        raise HTTPException(status_code=502, detail="模型服务暂时调用不了，请稍后再试") from exc
    logger.info(f"起草审核清单: {document_id} 条数={len(draft['checks'])} 用量={usage}")
    return {"success": True, "data": draft}


@router.get("/review-library", include_in_schema=False)
async def get_review_library(user: CurrentUser = Depends(get_current_user)):
    return {"success": True, "data": review_library.load_library()}
