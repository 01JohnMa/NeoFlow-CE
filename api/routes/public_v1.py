"""NeoFlow v1 public capability contract.

This module is a thin transport adapter over the existing ingestion,
admission, worker and result services.  The wire format (schemas, problems,
status and usage mapping) lives in ``api/contract/v1.py``; reading stored
rows into that format lives in ``services/public_v1_read_model.py``.  Job
polling and the extract submission itself are use cases of ``api/application``.
The legacy routes remain internal.
"""

from __future__ import annotations

import json
import os
import uuid
from functools import partial
from typing import Any, Awaitable, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Path, Query, Request, Response, UploadFile

from api.application.extract_admission import (
    ExtractSubmission,
    UploadDigest,
    digest_uploads,
    submit_extract,
)
# 轮询与可见性判定下沉到应用层；这里按旧名字绑定，既有测试仍从本模块按这些名字打桩。
from api.application.job_queries import await_batch_items, poll_job as _poll, visible_job as _visible
from api.contract.v1 import (
    CREATE_CLASSIFY_JOB_RESPONSES,
    CREATE_COMPARE_JOB_RESPONSES,
    CREATE_EXTRACT_JOB_RESPONSES,
    CREATE_PARSE_BATCH_RESPONSES,
    CREATE_PARSE_JOB_RESPONSES,
    CREATE_REVIEW_JOB_RESPONSES,
    CREATE_SPLIT_JOB_RESPONSES,
    DEFAULT_PAGE_SIZE,
    ENABLE_FORMULA,
    ENABLE_TABLE,
    FILE_URLS,
    GET_CLASSIFY_JOB_RESPONSES,
    GET_COMPARE_JOB_RESPONSES,
    GET_EXTRACT_JOB_RESPONSES,
    GET_PARSE_BATCH_RESPONSES,
    GET_PARSE_JOB_RESPONSES,
    GET_PARSE_JOB_RESULT_RESPONSES,
    GET_PARSE_JOB_TEXT_RESPONSES,
    GET_REVIEW_JOB_RESPONSES,
    GET_SPLIT_JOB_RESPONSES,
    IDEMPOTENCY_KEY,
    LANGUAGE,
    PAGE_SIZE,
    PAGE_TOKEN,
    PARSE_MODE,
    PREFER_QUERY,
    PREFER_SUBMIT,
    REMOVE_WATERMARK,
    RETRY_AFTER,
    TARGET_PAGES,
    WATERMARK_KEYWORDS,
    batch_resource,
    is_known_id,
    job_resource,
    job_status,
    next_page_token,
    page_offset,
    prefer_headers,
    raise_for_admission,
    raise_problem,
    wait_seconds,
)
from api.dependencies.auth import CurrentUser, require_v1_platform_or_user
from api.exceptions import AppException, AuthorizationError, ProblemError
from api.routes.parse import reject_forbidden_direct_fields
from services import platform_model_client, review_request_service, sorting_request_service
from services.document_ingestion import ingest_document_files, ingest_documents_separately
from services.parse_request_service import (
    ParseRequestError,
    normalize_document_ids,
    normalize_parse_options,
    normalize_target_pages,
    parse_request_service,
    resolve_parse_mode,
)
from services.public_v1_read_model import (
    can_view_batch,
    extract_evidence,
    extract_result_row,
    job_capability,
    job_template_code,
    page_texts,
    parse_result_row,
    sorting_result_row,
    usage_from_engine,
)
from services.remote_file import fetch_remote_upload
from services.supabase_service import supabase_service


router = APIRouter(tags=["AI Center v1"])
_MAX_PUBLIC_RESPONSE_BYTES = 1_900_000


async def _require_multipart_content_type(request: Request) -> None:
    content_type = (request.headers.get("content-type") or "").lower()
    if not content_type.startswith("multipart/form-data"):
        raise_problem(
            "UNSUPPORTED_MEDIA_TYPE",
            "不支持的媒体类型",
            415,
            "提交接口只接受 multipart/form-data 请求体",
        )


async def _uploads(files: Optional[List[UploadFile]], file_urls: Optional[List[str]], user: CurrentUser) -> tuple[List[UploadFile], UploadDigest]:
    supplied_files = files or []
    supplied_urls = [item.strip() for item in (file_urls or []) if item and item.strip()]
    if bool(supplied_files) == bool(supplied_urls):
        raise_problem("INVALID_INPUT", "请求参数无效", 422, "files 与 file_urls 必须且只能提供一种")
    if supplied_urls:
        try:
            supplied_files = [await fetch_remote_upload(url) for url in supplied_urls]
        except HTTPException as exc:
            raise_problem("INVALID_INPUT", "请求参数无效", 422, str(exc.detail), errors={"file_urls": [str(exc.detail)]})
    return supplied_files, await digest_uploads(supplied_files)


def _parse_options(parse_mode: Optional[str], language: Optional[str], enable_formula: Optional[bool], enable_table: Optional[bool], remove_watermark: Optional[bool], watermark_keywords: Optional[str], target_pages: Optional[str]) -> tuple[Optional[List[int]], Dict[str, Any]]:
    try:
        resolve_parse_mode(parse_mode)
        pages = normalize_target_pages(target_pages)
        keywords = [part.strip() for part in (watermark_keywords or "").split(",") if part.strip()] or None
        options = normalize_parse_options(language=language, enable_formula=enable_formula, enable_table=enable_table, remove_watermark=remove_watermark, watermark_keywords=keywords)
    except ParseRequestError as exc:
        raise_problem("INVALID_INPUT", "请求参数无效", 422, exc.message, errors={"request": [exc.message]})
    return pages, options


async def _admit_parse(files: List[UploadFile], digest: str, user: CurrentUser, *, key: Optional[str], parse_mode: Optional[str], language: Optional[str], enable_formula: Optional[bool], enable_table: Optional[bool], remove_watermark: Optional[bool], watermark_keywords: Optional[str], target_pages: Optional[str], separate: bool = False) -> Dict[str, Any]:
    if not user.tenant_id:
        raise AuthorizationError("请求没有有效的租户范围")
    pages, options = _parse_options(parse_mode, language, enable_formula, enable_table, remove_watermark, watermark_keywords, target_pages)
    if separate:
        documents = await ingest_documents_separately(files, user_id=user.user_id, tenant_id=user.tenant_id)
    else:
        documents = [await ingest_document_files(files, user_id=user.user_id, tenant_id=user.tenant_id)]
    document_ids = normalize_document_ids([item["document_id"] for item in documents])
    result = await parse_request_service.admit(
        tenant_id=user.tenant_id,
        requester_id=user.user_id,
        is_admin=user.is_tenant_admin(),
        document_ids=document_ids,
        parse_mode=parse_mode,
        target_pages=pages,
        idempotency_key=(key or "").strip() or None,
        options=options,
        request_fingerprint_extra={"file_sha256": digest},
        fingerprint_document_ids=[],
        platform_invocation_id=user.platform_context.invocation_id if user.platform_context else None,
    )
    if result.get("status") != "ok":
        await _discard_documents(documents)
    raise_for_admission(result)
    return {"result": result, "documents": documents}


async def _discard_documents(documents: List[Dict[str, Any]]) -> None:
    for document in documents:
        try:
            await supabase_service.delete_document(str(document.get("document_id")))
        except Exception:
            pass
        path = document.get("file_path")
        if path:
            try:
                os.remove(path)
            except OSError:
                pass


async def _parse_result(job: Dict[str, Any], user: CurrentUser) -> Dict[str, Any]:
    row = await parse_result_row(str(job["job_id"]), job.get("tenant_id"))
    if row is None:
        raise_problem("JOB_NOT_SUCCEEDED", "任务尚未成功", 409, "任务尚未成功，暂时没有解析结果")
    return row.get("data") or {}


def _fit_page(items: List[Any], offset: int, requested: int, build) -> List[Any]:
    """Keep a page below the gateway's 2 MB response ceiling."""
    selected = items[offset:offset + requested]
    while len(selected) > 1 and len(json.dumps(build(selected), ensure_ascii=False).encode("utf-8")) > _MAX_PUBLIC_RESPONSE_BYTES:
        selected = selected[:-1]
    if len(selected) == 1 and len(json.dumps(build(selected), ensure_ascii=False).encode("utf-8")) > _MAX_PUBLIC_RESPONSE_BYTES:
        raise_problem("FILE_TOO_LARGE", "响应过大", 413, "单页结果超过网关响应上限")
    return selected


def _fit_extract_evidence(body: Dict[str, Any]) -> Dict[str, Any]:
    """Keep an extract response below the gateway ceiling: clear quotes first, then evidence."""
    evidence = body.get("evidence")
    if not isinstance(evidence, dict):
        return body
    if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) <= _MAX_PUBLIC_RESPONSE_BYTES:
        return body
    for entry in evidence.values():
        if isinstance(entry, dict):
            entry["quotes"] = []
    if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > _MAX_PUBLIC_RESPONSE_BYTES:
        body["evidence"] = None
    return body


@router.post(
    "/parse-jobs",
    operation_id="create_parse_job",
    summary="提交解析任务",
    description=(
        "上传一份文档（files，可多个文件按顺序组装成一份）或给出文件链接（file_urls），异步解析为逐页结构化结果。"
        "默认立即返回 202 和任务资源，Location 指向查询地址，Retry-After 为建议轮询间隔；"
        "带 `Prefer: wait=N` 时窗口内完成返回 200。成功后用「获取解析结果」或「获取解析文本」读取内容。"
    ),
    responses=CREATE_PARSE_JOB_RESPONSES,
    openapi_extra={"x-ai-center-public": True},
)
async def create_parse_job(
    response: Response,
    files: Optional[List[UploadFile]] = File(None, description="要解析的文件，可传多个，按顺序组装成一份文档；与 file_urls 二选一。"),
    file_urls: Optional[List[str]] = Form(None, description=FILE_URLS + "与 files 二选一。"),
    parse_mode: Optional[str] = Form(None, description=PARSE_MODE), language: Optional[str] = Form(None, description=LANGUAGE),
    enable_formula: Optional[bool] = Form(None, description=ENABLE_FORMULA), enable_table: Optional[bool] = Form(None, description=ENABLE_TABLE),
    remove_watermark: Optional[bool] = Form(None, description=REMOVE_WATERMARK), watermark_keywords: Optional[str] = Form(None, description=WATERMARK_KEYWORDS), target_pages: Optional[str] = Form(None, description=TARGET_PAGES),
    prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_SUBMIT), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key", description=IDEMPOTENCY_KEY),
    _multipart: None = Depends(_require_multipart_content_type),
    user: CurrentUser = Depends(require_v1_platform_or_user()),
):
    uploads, digest = await _uploads(files, file_urls, user)
    admitted = await _admit_parse(uploads, digest.combined, key=idempotency_key, user=user, parse_mode=parse_mode, language=language, enable_formula=enable_formula, enable_table=enable_table, remove_watermark=remove_watermark, watermark_keywords=watermark_keywords, target_pages=target_pages)
    result = admitted["result"]
    job_id = (result.get("job_ids") or [None])[0]
    if not job_id:
        raise_problem("INTERNAL_ERROR", "内部错误", 500, "解析任务未返回任务标识")
    job = await _poll(str(job_id), wait_seconds(prefer))
    document_id = (job.get("document_ids") or [None])[0] or admitted["documents"][0].get("document_id")
    resource = job_resource(job, extra={"document_id": document_id})
    if prefer is None or resource["status"] in ("running", "queued"):
        response.status_code = 202
        response.headers["Location"] = f"/api/v1/parse-jobs/{job_id}"
        response.headers["Retry-After"] = RETRY_AFTER
    else:
        response.status_code = 200
        if resource["status"] == "succeeded":
            try:
                data = await _parse_result(job, user)
                resource["page_count"] = len(data.get("pages") or [])
            except (AppException, ProblemError):
                pass
    response.headers.update(prefer_headers(prefer, waited=(wait_seconds(prefer) or 0) > 0))
    return resource


@router.get(
    "/parse-jobs/{id}",
    operation_id="get_parse_job",
    summary="查询解析任务",
    description="返回解析任务的状态和进度，成功后带 page_count。任务未结束时响应带 Retry-After。",
    responses=GET_PARSE_JOB_RESPONSES,
    openapi_extra={"x-ai-center-public": True},
)
async def get_parse_job(response: Response, id: str = Path(..., description="解析任务 ID，即提交响应里的 id"), prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_QUERY), user: CurrentUser = Depends(require_v1_platform_or_user())):
    job = await _visible(await _poll(id, wait_seconds(prefer)), user)
    extra: Dict[str, Any] = {}
    ids = job.get("document_ids") or []
    if ids:
        extra["document_id"] = ids[0]
    if job_status(job.get("status")) == "succeeded":
        row = await parse_result_row(id, job.get("tenant_id"))
        if row:
            extra["page_count"] = len((row.get("data") or {}).get("pages") or [])
    resource = job_resource(job, extra=extra)
    response.headers.update(prefer_headers(prefer, waited=(wait_seconds(prefer) or 0) > 0))
    if resource["status"] in ("queued", "running"):
        response.headers["Retry-After"] = RETRY_AFTER
    return resource


@router.get(
    "/parse-jobs/{id}/result",
    operation_id="get_parse_job_result",
    summary="获取解析结果",
    description=(
        "按页返回结构化解析结果：每页的 Markdown 和版面块（类型、坐标、文本、表格 HTML、公式）。"
        "默认每次 10 页，响应带 next_page_token 时用它取下一批。任务未成功返回 409。"
    ),
    responses=GET_PARSE_JOB_RESULT_RESPONSES,
    openapi_extra={"x-ai-center-public": True},
)
async def get_parse_job_result(response: Response, id: str = Path(..., description="解析任务 ID"), page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=50, description=PAGE_SIZE), page_token: Optional[str] = Query(None, description=PAGE_TOKEN), prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_QUERY), user: CurrentUser = Depends(require_v1_platform_or_user())):
    job = await _visible(await _poll(id, wait_seconds(prefer)), user)
    response.headers.update(prefer_headers(prefer, waited=(wait_seconds(prefer) or 0) > 0))
    if job_status(job.get("status")) in ("queued", "running"):
        response.headers["Retry-After"] = RETRY_AFTER
    data = await _parse_result(job, user)
    pages = list(data.get("pages") or [])
    offset = page_offset(page_token, len(pages))
    selected = _fit_page(pages, offset, page_size, lambda page_items: {"page_count": len(pages), "pages": page_items})
    body: Dict[str, Any] = {"page_count": len(pages), "pages": selected}
    token = next_page_token(offset + len(selected), len(pages))
    if token:
        body["next_page_token"] = token
    return body


@router.get(
    "/parse-jobs/{id}/text",
    operation_id="get_parse_job_text",
    summary="获取解析文本",
    description=(
        "按页返回纯文本，每个版面块一行、行首带块 ID，适合直接交给大模型并按块 ID 引用原文。"
        "可用 pages 取指定页，或用 page_size、page_token 分页。任务未成功返回 409。"
    ),
    responses=GET_PARSE_JOB_TEXT_RESPONSES,
    openapi_extra={"x-ai-center-public": True},
)
async def get_parse_job_text(response: Response, id: str = Path(..., description="解析任务 ID"), pages: Optional[str] = Query(None, description="只返回指定页，页号从 1 开始，如 1,3,5-10；指定后不分页。"), page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=50, description=PAGE_SIZE), page_token: Optional[str] = Query(None, description=PAGE_TOKEN), prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_QUERY), user: CurrentUser = Depends(require_v1_platform_or_user())):
    job = await _visible(await _poll(id, wait_seconds(prefer)), user)
    response.headers.update(prefer_headers(prefer, waited=(wait_seconds(prefer) or 0) > 0))
    if job_status(job.get("status")) in ("queued", "running"):
        response.headers["Retry-After"] = RETRY_AFTER
    data = await _parse_result(job, user)
    all_pages = list(data.get("pages") or [])
    if pages:
        try:
            selected_numbers = set(normalize_target_pages(pages) or [])
        except ParseRequestError as exc:
            raise_problem("INVALID_INPUT", "请求参数无效", 422, exc.message, errors={"pages": [exc.message]})
        selected_pages = [page for page in all_pages if page.get("page_no") in selected_numbers]
        selected_pages = _fit_page(selected_pages, 0, len(selected_pages), lambda page_items: {"page_count": len(all_pages), "pages": page_texts(page_items)})
        return {"page_count": len(all_pages), "pages": page_texts(selected_pages)}
    offset = page_offset(page_token, len(all_pages))
    selected = _fit_page(all_pages, offset, page_size, lambda page_items: {"page_count": len(all_pages), "pages": page_texts(page_items)})
    body: Dict[str, Any] = {"page_count": len(all_pages), "pages": page_texts(selected)}
    token = next_page_token(offset + len(selected), len(all_pages))
    if token:
        body["next_page_token"] = token
    return body


@router.post(
    "/parse-batches",
    operation_id="create_parse_batch",
    summary="提交批量解析",
    description=(
        "一次提交多个文件，每个文件各自解析成一份文档、各对应一个解析任务，一批最多 50 个。"
        "文件来源三选一：files、file_urls、document_ids。默认立即返回 202 和批次资源，用「查询批量解析」跟踪；"
        "items[].job_id 可用解析任务的接口取各自结果。"
    ),
    responses=CREATE_PARSE_BATCH_RESPONSES,
    openapi_extra={"x-ai-center-public": True},
)
async def create_parse_batch(
    response: Response,
    files: Optional[List[UploadFile]] = File(None, description="要解析的文件，可传多个，每个文件各自解析；与 file_urls、document_ids 三选一。"),
    file_urls: Optional[List[str]] = Form(None, description=FILE_URLS + "与 files、document_ids 三选一。"),
    document_ids: Optional[List[str]] = Form(None, description="已上传文档的 ID（如解析任务资源里的 document_id），可传多个；与 files、file_urls 三选一。"),
    parse_mode: Optional[str] = Form(None, description=PARSE_MODE), language: Optional[str] = Form(None, description=LANGUAGE), enable_formula: Optional[bool] = Form(None, description=ENABLE_FORMULA), enable_table: Optional[bool] = Form(None, description=ENABLE_TABLE), remove_watermark: Optional[bool] = Form(None, description=REMOVE_WATERMARK), watermark_keywords: Optional[str] = Form(None, description=WATERMARK_KEYWORDS), target_pages: Optional[str] = Form(None, description=TARGET_PAGES),
    prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_SUBMIT), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key", description=IDEMPOTENCY_KEY), _multipart: None = Depends(_require_multipart_content_type), user: CurrentUser = Depends(require_v1_platform_or_user()),
):
    sources = int(bool(files)) + int(bool(file_urls)) + int(bool(document_ids))
    if sources != 1:
        raise_problem("INVALID_INPUT", "请求参数无效", 422, "files、file_urls、document_ids 必须且只能提供一种")
    if document_ids:
        try:
            pages, options = _parse_options(parse_mode, language, enable_formula, enable_table, remove_watermark, watermark_keywords, target_pages)
            normalized = normalize_document_ids(document_ids)
        except ParseRequestError as exc:
            raise_problem("INVALID_INPUT", "请求参数无效", 422, exc.message)
        result = await parse_request_service.admit(tenant_id=user.tenant_id, requester_id=user.user_id, is_admin=user.is_tenant_admin(), document_ids=normalized, parse_mode=parse_mode, target_pages=pages, idempotency_key=idempotency_key, options=options, platform_invocation_id=user.platform_context.invocation_id if user.platform_context else None)
        raise_for_admission(result)
    else:
        uploads, digest = await _uploads(files, file_urls, user)
        if len(uploads) > 50:
            raise_problem("INVALID_INPUT", "请求参数无效", 422, "一批最多 50 个文件")
        admitted = await _admit_parse(uploads, digest.combined, key=idempotency_key, user=user, parse_mode=parse_mode, language=language, enable_formula=enable_formula, enable_table=enable_table, remove_watermark=remove_watermark, watermark_keywords=watermark_keywords, target_pages=target_pages, separate=True)
        result = admitted["result"]
    request_id = result.get("request_id")
    if not request_id:
        raise_problem("INTERNAL_ERROR", "内部错误", 500, "批次未返回批次标识")
    items = await parse_request_service.list_request_items(str(request_id))
    row = await parse_request_service.get_request(str(request_id)) or {}
    batch = await _batch_resource(str(request_id), items, user, prefer, created_at=row.get("created_at"))
    if prefer is None or batch["status"] in ("queued", "running"):
        response.status_code = 202
        response.headers["Location"] = f"/api/v1/parse-batches/{request_id}"
        response.headers["Retry-After"] = RETRY_AFTER
    else:
        response.status_code = 200
    response.headers.update(prefer_headers(prefer, waited=(wait_seconds(prefer) or 0) > 0))
    return batch


async def _batch_resource(request_id: str, items: List[Dict[str, Any]], user: CurrentUser, prefer: Optional[str], *, created_at: Any = None) -> Dict[str, Any]:
    items = await await_batch_items(request_id, items, wait_seconds(prefer))
    return batch_resource(request_id, items, created_at=created_at)


@router.get(
    "/parse-batches/{id}",
    operation_id="get_parse_batch",
    summary="查询批量解析",
    description=(
        "返回批次整体状态、计数和每个条目的状态。status 为 succeeded 表示所有条目都已结束，"
        "其中可能有失败条目，看 counts.failed 和 items[].status。批次未结束时响应带 Retry-After。"
    ),
    responses=GET_PARSE_BATCH_RESPONSES,
    openapi_extra={"x-ai-center-public": True},
)
async def get_parse_batch(response: Response, id: str = Path(..., description="批次 ID，即提交响应里的 id"), prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_QUERY), user: CurrentUser = Depends(require_v1_platform_or_user())):
    if not is_known_id(id):
        raise_problem("JOB_NOT_FOUND", "批次不存在", 404, "批次不存在")
    row = await parse_request_service.get_request(id)
    if not row or not can_view_batch(row, user):
        raise_problem("JOB_NOT_FOUND", "批次不存在", 404, "批次不存在")
    items = await parse_request_service.list_request_items(id)
    if not items:
        raise_problem("JOB_NOT_FOUND", "批次不存在", 404, "批次不存在")
    body = await _batch_resource(id, items, user, prefer, created_at=row.get("created_at"))
    response.headers.update(prefer_headers(prefer, waited=(wait_seconds(prefer) or 0) > 0))
    if body["status"] in ("queued", "running"):
        response.headers["Retry-After"] = RETRY_AFTER
    return body


@router.post(
    "/extract-jobs",
    operation_id="create_extract_job",
    summary="提交抽取任务",
    description=(
        "上传文档（files）或给出链接（file_urls），按字段抽取结构化值。字段可以只传 template_code 复用已发布模板，"
        "也可以传 fields 或 data_schema 按本次声明抽取（两者只能选一个），模板编码加 fields 时继承模板里同名字段的说明。"
        "默认立即返回 202；带 `Prefer: wait=N` 时窗口内完成返回 200 和 result、evidence。"
    ),
    responses=CREATE_EXTRACT_JOB_RESPONSES,
    openapi_extra={"x-ai-center-public": True},
)
async def create_extract_job(
    request: Request, response: Response,
    files: Optional[List[UploadFile]] = File(None, description="要抽取的文件，可传多个，按顺序拼成一份文档；与 file_urls 二选一。"),
    file_urls: Optional[List[str]] = Form(None, description=FILE_URLS + "与 files 二选一。"),
    template_code: Optional[str] = Form(None, description="抽取模板编码。只传编码时用模板已发布的字段；服务端没有该编码时以它登记新模板。"),
    fields: Optional[str] = Form(None, description='待抽取字段的 JSON 数组字符串，可只写字段名，如 ["项目名称","申办方"]；叫法与模板不同时，可在字段对象里用 standard_key 指明模板里的字段键；与 data_schema 二选一。'),
    data_schema: Optional[str] = Form(None, description="字段声明 JSON 对象，或标准 JSON Schema（type=object 加 properties，根级 description 作为整体抽取说明）；与 fields 二选一。"),
    cite_sources: bool = Form(
        True,
        description="默认返回逐字段出处。传 false 时 evidence 为 null，找不到出处的值也照常返回，少一道防编造的检查。",
    ),
    catalog: Optional[str] = Form(
        None,
        description="可选：调用方目录，用来把抽到的名称对齐到调用方自己的清单（如机构库）。"
        "格式：JSON 数组字符串，1–20000 个对象，键为字符串、值为字符串或 null，序列化后不超过 4 MiB。"
        "只有同时满足两个条件的模板才接受，否则返回 422：模板 schema 声明了目录字段"
        "（x-neoflow-catalog-key 或 x-neoflow-catalog-derived）；模板为 Agentic 档"
        "（extraction_strategy 为 source_page_routed 或 agentic_source_page_routed，target=per_doc）。"
        "目录不进提示词，模型抽取时用 lookup 工具按名称查。"
        "x-neoflow-catalog-key 字段只能取目录对应列里的值，不在目录里的值被清空；"
        "x-neoflow-catalog-derived 字段依据查询结果判断；两类字段的出处都标为来自目录，其余字段的值和出处仍只来自原文。"
        "同一个 Idempotency-Key 换了目录算不同请求（422 IDEMPOTENCY_KEY_REUSED）。不传时行为与以前完全相同。",
    ),
    prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_SUBMIT), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key", description=IDEMPOTENCY_KEY), _multipart: None = Depends(_require_multipart_content_type), user: CurrentUser = Depends(require_v1_platform_or_user()),
):
    uploads, digest = await _uploads(files, file_urls, user)
    # 受理在应用服务里一次走完，幂等键的预留与绑定也在那里：路由不再 complete / release。
    # 上传摘要随提交带过去，应用服务不再读第二遍文件。
    admitted = await submit_extract(
        ExtractSubmission(
            user=user, uploads=uploads, digest=digest,
            template_code=template_code, fields=fields, data_schema=data_schema,
            cite_sources=cite_sources, idempotency_key=idempotency_key,
            catalog=catalog,
        ),
        request_guard=lambda: reject_forbidden_direct_fields(request),
    )
    job_id = admitted.job_id
    if not job_id:
        raise_problem("INTERNAL_ERROR", "内部错误", 500, "抽取任务未返回任务标识")
    job = await _visible(await _poll(job_id, wait_seconds(prefer)), user)
    resource = job_resource(job, extra={"template_code": await job_template_code(job)})
    if resource["status"] == "succeeded":
        row = await extract_result_row(str(job["job_id"]), job.get("tenant_id"))
        if row:
            resource["result"] = row.get("data")
            resource["usage"] = usage_from_engine(row.get("engine")) if not job.get("usage") else resource["usage"]
            resource["evidence"] = await extract_evidence(job, row)
    _fit_extract_evidence(resource)
    if prefer is None or resource["status"] in ("queued", "running"):
        response.status_code = 202
        response.headers["Location"] = f"/api/v1/extract-jobs/{job['job_id']}"
        response.headers["Retry-After"] = RETRY_AFTER
    else:
        response.status_code = 200
    response.headers.update(prefer_headers(prefer, waited=(wait_seconds(prefer) or 0) > 0))
    return resource


@router.get(
    "/extract-jobs/{id}",
    operation_id="get_extract_job",
    summary="查询抽取任务",
    description="返回抽取任务的状态；成功后 result 为字段值，evidence 按字段给出证据状态、页码和原文片段。任务未结束时响应带 Retry-After。",
    responses=GET_EXTRACT_JOB_RESPONSES,
    openapi_extra={"x-ai-center-public": True},
)
async def get_extract_job(response: Response, id: str = Path(..., description="抽取任务 ID，即提交响应里的 id"), prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_QUERY), user: CurrentUser = Depends(require_v1_platform_or_user())):
    job = await _visible(await _poll(id, wait_seconds(prefer)), user)
    template_code = await job_template_code(job)
    result = evidence = None
    if job_status(job.get("status")) == "succeeded":
        row = await extract_result_row(id, job.get("tenant_id"))
        if row:
            result = row.get("data")
            usage = None if job.get("usage") else usage_from_engine(row.get("engine"))
            evidence = await extract_evidence(job, row)
        else:
            usage = None
    else:
        usage = None
    body = job_resource(job, result=result, usage=usage, extra={"template_code": template_code})
    if "result" in body:
        body["evidence"] = evidence
    _fit_extract_evidence(body)
    response.headers.update(prefer_headers(prefer, waited=(wait_seconds(prefer) or 0) > 0))
    if body["status"] in ("queued", "running"):
        response.headers["Retry-After"] = RETRY_AFTER
    return body


# ---- 分类与拆分：同一套受理和查询，只是规则选项和结果形状不同 ----

_SORTING_ERRORS = {
    "INVALID_INPUT": ("请求参数无效", 422),
    "TEMPLATE_NOT_FOUND": ("模板不存在", 404),
}
_SORTING_FILES = "要处理的文件，可传多个，按顺序拼成一份文档；与 file_urls、document_id 三选一。"
_SORTING_FILE_URLS = FILE_URLS + "与 files、document_id 三选一。"
_SORTING_DOCUMENT_ID = "已上传文档的 ID（如解析任务资源里的 document_id）；与 files、file_urls 三选一。"
_CATEGORIES = (
    '类别清单，JSON 数组字符串，如 [{"name":"发票","description":"增值税发票"},{"name":"合同"}]；'
    "只给名称时可直接写字符串。name 1–200 字、不能重复，description 最多 2000 字。与 template_code 二选一。"
)
_INSTRUCTIONS = "补充说明，最多 5000 字；只能和 categories 一起传。"
_SORTING_PARSE_MODE = "解析模式：pipeline（默认）或 vlm；只在文档还没有完整解析结果、需要先解析时使用。"


def _raise_sorting_error(exc: sorting_request_service.SortingRequestError) -> None:
    title, status = _SORTING_ERRORS.get(exc.code, ("请求参数无效", 422))
    errors = {"request": [exc.message]} if status == 422 else None
    raise_problem(exc.code, title, status, exc.message, errors=errors)


def _parse_json_array(value: Optional[str], field: str) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except ValueError:
        message = f"{field} 必须是 JSON 数组字符串"
        raise_problem("INVALID_INPUT", "请求参数无效", 422, message, errors={field: [message]})


def _refuse_oversized(body: Dict[str, Any]) -> Dict[str, Any]:
    """中台网关收到超过 2 MB 的响应会报 502，这里先说清原因；不经中台的部署没有这个上限。"""
    if (platform_model_client.model_access_mode() == "relay"
            and len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > _MAX_PUBLIC_RESPONSE_BYTES):
        raise_problem(
            "FILE_TOO_LARGE", "响应过大", 413,
            "结果超过网关 2 MB 响应上限。请减少一次提交的文档或条目；比对请确认两份文档是同一份材料的两个版本",
        )
    return body


def _sorting_resource(job: Dict[str, Any], row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    spec = job.get("execution_spec") or {}
    usage = usage_from_engine(row.get("engine")) if row and not job.get("usage") else None
    return job_resource(job, result=row.get("data") if row else None, usage=usage, extra={
        "document_id": (job.get("document_ids") or [None])[0],
        "template_code": (spec.get("template") or {}).get("code") or "",
    })


async def _sorting_row(job: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if job_status(job.get("status")) != "succeeded":
        return None
    return await sorting_result_row(str(job["job_id"]), job.get("tenant_id"))


async def _create_sorting_job(
    kind: str, request: Request, response: Response, *, user: CurrentUser,
    files: Optional[List[UploadFile]], file_urls: Optional[List[str]], document_id: Optional[str],
    template_code: Optional[str], categories: Optional[str], instructions: Optional[str],
    max_pages: Optional[int] = None, allow_uncategorized: Optional[str] = None,
    parse_mode: Optional[str], prefer: Optional[str], idempotency_key: Optional[str],
) -> Dict[str, Any]:
    if not user.tenant_id:
        raise AuthorizationError("请求没有有效的租户范围")
    await reject_forbidden_direct_fields(request)
    if sum(map(bool, (files, file_urls, document_id))) != 1:
        message = "files、file_urls、document_id 必须且只能提供一种"
        raise_problem("INVALID_INPUT", "请求参数无效", 422, message, errors={"request": [message]})
    # 规则和解析模式在落盘之前校验，请求写错时不留下文件。
    try:
        rules, template = await sorting_request_service.resolve_rules(
            kind, tenant_id=user.tenant_id, template_code=template_code or None,
            categories=_parse_json_array(categories, "categories"), instructions=instructions,
            max_pages=max_pages, allow_uncategorized=allow_uncategorized,
        )
    except sorting_request_service.SortingRequestError as exc:
        _raise_sorting_error(exc)
    _parse_options(parse_mode, None, None, None, None, None, None)

    documents: List[Dict[str, Any]] = []
    fingerprint_extra = None
    if document_id:
        if not is_known_id(document_id):
            raise_for_admission({"status": "not_found"})
    else:
        uploads, digest = await _uploads(files, file_urls, user)
        documents = [await ingest_document_files(uploads, user_id=user.user_id, tenant_id=user.tenant_id)]
        document_id = documents[0]["document_id"]
        fingerprint_extra = {"file_sha256": digest.combined}

    try:
        result = await sorting_request_service.admit(
            kind,
            tenant_id=user.tenant_id,
            requester_id=user.user_id,
            is_admin=user.is_tenant_admin(),
            document_id=str(document_id),
            rules=rules,
            template=template,
            parse_mode=parse_mode or None,
            idempotency_key=(idempotency_key or "").strip() or None,
            request_fingerprint_extra=fingerprint_extra,
            platform_invocation_id=user.platform_context.invocation_id if user.platform_context else None,
        )
    except sorting_request_service.SortingRequestError as exc:
        await _discard_documents(documents)
        _raise_sorting_error(exc)
    # reused 返回的是原任务和它原来的文档，这次上传的副本同样丢掉。
    if result.get("status") != "ok":
        await _discard_documents(documents)
    raise_for_admission(result)

    job_id = result.get("job_id")
    if not job_id:
        raise_problem("INTERNAL_ERROR", "内部错误", 500, "任务未返回任务标识")
    job = await _visible(await _poll(str(job_id), wait_seconds(prefer)), user)
    return _submitted(response, kind, str(job_id), prefer, _sorting_resource(job, await _sorting_row(job)))


def _submitted(response: Response, kind: str, job_id: str, prefer: Optional[str], resource: Dict[str, Any]) -> Dict[str, Any]:
    """提交接口的响应状态与头：没带 Prefer 或任务还没结束为 202，否则 200。"""
    _refuse_oversized(resource)
    if prefer is None or resource["status"] in ("queued", "running"):
        response.status_code = 202
        response.headers["Location"] = f"/api/v1/{kind}-jobs/{job_id}"
        response.headers["Retry-After"] = RETRY_AFTER
    else:
        response.status_code = 200
    response.headers.update(prefer_headers(prefer, waited=(wait_seconds(prefer) or 0) > 0))
    return resource


async def _get_sorting_job(kind: str, response: Response, job_id: str, prefer: Optional[str], user: CurrentUser) -> Dict[str, Any]:
    job = await _visible(await _poll(job_id, wait_seconds(prefer)), user)
    if job_capability(job) != kind:
        raise_problem("JOB_NOT_FOUND", "任务不存在", 404, "任务不存在")
    body = _refuse_oversized(_sorting_resource(job, await _sorting_row(job)))
    response.headers.update(prefer_headers(prefer, waited=(wait_seconds(prefer) or 0) > 0))
    if body["status"] in ("queued", "running"):
        response.headers["Retry-After"] = RETRY_AFTER
    return body


@router.post(
    "/classify-jobs",
    operation_id="create_classify_job",
    openapi_extra={"x-ai-center-public": True},
    summary="提交分类任务",
    description=(
        "上传文档（files）、给出链接（file_urls）或指定已上传的文档（document_id），判断整份文档属于类别清单里的哪一类。"
        "类别清单直接传 categories，或用 template_code 引用已发布模板（两者只能选一个）。"
        "文档还没有完整解析结果时先解析。默认立即返回 202；带 `Prefer: wait=N` 时窗口内完成返回 200。"
        "成功后 result 给出类别、把握程度（high、medium、low）、理由、依据页和实际读了几页。"
    ),
    responses=CREATE_CLASSIFY_JOB_RESPONSES,
)
async def create_classify_job(
    request: Request, response: Response,
    files: Optional[List[UploadFile]] = File(None, description=_SORTING_FILES),
    file_urls: Optional[List[str]] = Form(None, description=_SORTING_FILE_URLS),
    document_id: Optional[str] = Form(None, description=_SORTING_DOCUMENT_ID),
    template_code: Optional[str] = Form(None, description="已发布的分类模板编码；与 categories 二选一。"),
    categories: Optional[str] = Form(None, description=_CATEGORIES),
    instructions: Optional[str] = Form(None, description=_INSTRUCTIONS),
    max_pages: Optional[int] = Form(None, ge=1, description="只看前 N 页；不传从第 1 页起读到放得进一次模型调用为止。只能和 categories 一起传。"),
    parse_mode: Optional[str] = Form(None, description=_SORTING_PARSE_MODE),
    prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_SUBMIT), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key", description=IDEMPOTENCY_KEY), _multipart: None = Depends(_require_multipart_content_type), user: CurrentUser = Depends(require_v1_platform_or_user()),
):
    return await _create_sorting_job(
        "classify", request, response, user=user, files=files, file_urls=file_urls, document_id=document_id,
        template_code=template_code, categories=categories, instructions=instructions, max_pages=max_pages,
        parse_mode=parse_mode, prefer=prefer, idempotency_key=idempotency_key,
    )


@router.get(
    "/classify-jobs/{id}",
    operation_id="get_classify_job",
    openapi_extra={"x-ai-center-public": True},
    summary="查询分类任务",
    description="返回分类任务的状态；成功后 result 为类别、把握程度、理由和依据页。任务未结束时响应带 Retry-After。",
    responses=GET_CLASSIFY_JOB_RESPONSES,
)
async def get_classify_job(response: Response, id: str = Path(..., description="分类任务 ID，即提交响应里的 id"), prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_QUERY), user: CurrentUser = Depends(require_v1_platform_or_user())):
    return await _get_sorting_job("classify", response, id, prefer, user)


@router.post(
    "/split-jobs",
    operation_id="create_split_job",
    openapi_extra={"x-ai-center-public": True},
    summary="提交拆分任务",
    description=(
        "上传文档（files）、给出链接（file_urls）或指定已上传的文档（document_id），把一个装了多份材料的文件按页分成段，每段归到类别清单里的一类；相邻的同类材料分成多段。"
        "类别清单直接传 categories，或用 template_code 引用已发布模板（两者只能选一个）。"
        "文档还没有完整解析结果时先解析。默认立即返回 202；带 `Prefer: wait=N` 时窗口内完成返回 200。"
        "成功后 result 给出每段的类别、起止页和把握程度。"
    ),
    responses=CREATE_SPLIT_JOB_RESPONSES,
)
async def create_split_job(
    request: Request, response: Response,
    files: Optional[List[UploadFile]] = File(None, description=_SORTING_FILES),
    file_urls: Optional[List[str]] = Form(None, description=_SORTING_FILE_URLS),
    document_id: Optional[str] = Form(None, description=_SORTING_DOCUMENT_ID),
    template_code: Optional[str] = Form(None, description="已发布的拆分模板编码；与 categories 二选一。"),
    categories: Optional[str] = Form(None, description=_CATEGORIES),
    instructions: Optional[str] = Form(None, description=_INSTRUCTIONS),
    allow_uncategorized: Optional[str] = Form(None, description="不属于任何类别的页：include（默认）单独成段、forbid 必须归入某一类、omit 不返回段但列出页号。只能和 categories 一起传。"),
    parse_mode: Optional[str] = Form(None, description=_SORTING_PARSE_MODE),
    prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_SUBMIT), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key", description=IDEMPOTENCY_KEY), _multipart: None = Depends(_require_multipart_content_type), user: CurrentUser = Depends(require_v1_platform_or_user()),
):
    return await _create_sorting_job(
        "split", request, response, user=user, files=files, file_urls=file_urls, document_id=document_id,
        template_code=template_code, categories=categories, instructions=instructions, allow_uncategorized=allow_uncategorized,
        parse_mode=parse_mode, prefer=prefer, idempotency_key=idempotency_key,
    )


@router.get(
    "/split-jobs/{id}",
    operation_id="get_split_job",
    openapi_extra={"x-ai-center-public": True},
    summary="查询拆分任务",
    description="返回拆分任务的状态；成功后 result 为各段的类别、起止页和把握程度。任务未结束时响应带 Retry-After。",
    responses=GET_SPLIT_JOB_RESPONSES,
)
async def get_split_job(response: Response, id: str = Path(..., description="拆分任务 ID，即提交响应里的 id"), prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_QUERY), user: CurrentUser = Depends(require_v1_platform_or_user())):
    return await _get_sorting_job("split", response, id, prefer, user)


# ---- 审核与比对：受理与分类、拆分同一套做法，但每个文件各是一份文档 ----

MAX_REVIEW_DOCUMENTS = 10
MAX_LABEL_CHARS = 50
_REVIEW_FILES = "要审核的文件，1–10 个，每个文件是一份文档；与 file_urls、document_ids 三选一。"
_REVIEW_FILE_URLS = FILE_URLS + "每个链接是一份文档；与 files、document_ids 三选一。"
_REVIEW_DOCUMENT_IDS = "已上传文档的 ID，1–10 个、不重复；与 files、file_urls 三选一。"
_LABELS = (
    '每份文档的标签，JSON 数组字符串，如 ["采购订单","发票"]；长度和顺序与文档一致，'
    "不需要标签的位置写 null；每个最多 50 字。"
)
_CHECKS = (
    '审核点清单，JSON 数组字符串，如 [{"name":"金额一致","requirement":"发票金额不得超过订单金额","severity":"high"}]；'
    "只给名称时可直接写字符串。1–200 个，name 1–200 字、不能重复，requirement 最多 2000 字（不传时名称即要求），"
    "severity 为 high、medium（默认）或 low。与 template_code 二选一。"
)
_REVIEW_INSTRUCTIONS = "补充说明，最多 5000 字；只能和 checks 一起传。"
_DOCUMENT_LABELS = (
    '这份清单预期的文档标签，JSON 数组字符串，如 ["采购订单","发票","收货单"]；最多 10 个、不能重复，每个 1–50 字。'
    "只给页面和模型作提示，受理时不核对。只能和 checks 一起传。"
)


def _document_labels(labels: Optional[str], count: int) -> List[Optional[str]]:
    values = _parse_json_array(labels, "labels")
    if values is None:
        return [None] * count
    message = None
    if not isinstance(values, list) or not all(item is None or isinstance(item, str) for item in values):
        message = "labels 必须是由文字或 null 组成的数组"
    elif len(values) != count:
        message = f"labels 的长度必须与文档数一致（{count} 个）"
    elif any(item and len(item.strip()) > MAX_LABEL_CHARS for item in values):
        message = f"每个标签最多 {MAX_LABEL_CHARS} 字"
    if message:
        raise_problem("INVALID_INPUT", "请求参数无效", 422, message, errors={"labels": [message]})
    return [(item or "").strip() or None for item in values]


def _documents_resource(job: Dict[str, Any], row: Optional[Dict[str, Any]], **extra: Any) -> Dict[str, Any]:
    usage = usage_from_engine(row.get("engine")) if row and not job.get("usage") else None
    return job_resource(job, result=row.get("data") if row else None, usage=usage, extra={
        "document_ids": [str(item) for item in job.get("document_ids") or []],
        **extra,
    })


def _review_resource(job: Dict[str, Any], row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    spec = job.get("execution_spec") or {}
    return _documents_resource(job, row, template_code=(spec.get("template") or {}).get("code") or "")


def _supplied_documents(
    files: Optional[List[UploadFile]], file_urls: Optional[List[str]], document_ids: Optional[List[str]],
    count_error: Callable[[int], Optional[str]],
) -> List[Any]:
    """三种给文档的方式恰好用一种；返回给出的那一组，一项一份文档。"""
    supplied = [values for values in (files, file_urls, document_ids) if values]
    message = None
    if len(supplied) != 1:
        message = "files、file_urls、document_ids 必须且只能提供一种"
    elif problem := count_error(len(supplied[0])):
        message = problem
    elif document_ids and len({item.lower() for item in document_ids}) != len(document_ids):
        message = "document_ids 不能重复"
    if message:
        raise_problem("INVALID_INPUT", "请求参数无效", 422, message, errors={"request": [message]})
    return supplied[0]


async def _submit_documents_job(
    kind: str, response: Response, *, user: CurrentUser,
    files: Optional[List[UploadFile]], file_urls: Optional[List[str]], document_ids: Optional[List[str]],
    labels: List[Optional[str]], admit: Callable[..., Awaitable[Dict[str, Any]]],
    resource: Callable[..., Dict[str, Any]], parse_mode: Optional[str],
    prefer: Optional[str], idempotency_key: Optional[str],
) -> Dict[str, Any]:
    """多文档任务从落盘到返回任务资源；参数都已校验过。labels 与文档一一对应。"""
    documents: List[Dict[str, Any]] = []
    fingerprint_extra = None
    if document_ids:
        if not all(is_known_id(item) for item in document_ids):
            raise_for_admission({"status": "not_found"})
        ids = [str(uuid.UUID(item)) for item in document_ids]  # 库里是小写，标签要按同一个写法对上
    else:
        uploads, digest = await _uploads(files, file_urls, user)
        # 空的链接项在取回时被略过，文档数要按实际取到的再对一次。
        if len(uploads) != len(labels):
            message = "file_urls 里不能有空链接"
            raise_problem("INVALID_INPUT", "请求参数无效", 422, message, errors={"file_urls": [message]})
        documents = await ingest_documents_separately(uploads, user_id=user.user_id, tenant_id=user.tenant_id)
        ids = [str(item["document_id"]) for item in documents]
        fingerprint_extra = {"file_sha256": digest.combined}

    try:
        result = await admit(
            tenant_id=user.tenant_id,
            requester_id=user.user_id,
            is_admin=user.is_tenant_admin(),
            documents=[{"document_id": item, "label": label} for item, label in zip(ids, labels)],
            parse_mode=parse_mode or None,
            idempotency_key=(idempotency_key or "").strip() or None,
            request_fingerprint_extra=fingerprint_extra,
            platform_invocation_id=user.platform_context.invocation_id if user.platform_context else None,
        )
    except sorting_request_service.SortingRequestError as exc:
        await _discard_documents(documents)
        _raise_sorting_error(exc)
    # reused 返回的是原任务和它原来的文档，这次上传的副本同样丢掉。
    if result.get("status") != "ok":
        await _discard_documents(documents)
    raise_for_admission(result)

    job_id = result.get("job_id")
    if not job_id:
        raise_problem("INTERNAL_ERROR", "内部错误", 500, "任务未返回任务标识")
    job = await _visible(await _poll(str(job_id), wait_seconds(prefer)), user)
    return _submitted(response, kind, str(job_id), prefer, resource(job, await _sorting_row(job)))


async def _get_documents_job(
    kind: str, response: Response, job_id: str, prefer: Optional[str], user: CurrentUser,
    resource: Callable[..., Dict[str, Any]],
) -> Dict[str, Any]:
    job = await _visible(await _poll(job_id, wait_seconds(prefer)), user)
    if job_capability(job) != kind:
        raise_problem("JOB_NOT_FOUND", "任务不存在", 404, "任务不存在")
    body = _refuse_oversized(resource(job, await _sorting_row(job)))
    response.headers.update(prefer_headers(prefer, waited=(wait_seconds(prefer) or 0) > 0))
    if body["status"] in ("queued", "running"):
        response.headers["Retry-After"] = RETRY_AFTER
    return body


@router.post(
    "/review-jobs",
    operation_id="create_review_job",
    openapi_extra={"x-ai-center-public": True},
    summary="提交审核任务",
    description=(
        "上传文档（files）、给出链接（file_urls）或指定已上传的文档（document_ids），按审核点清单逐条审核；"
        "一次 1–10 份文档，每个文件或链接是一份文档。审核点直接传 checks，或用 template_code 引用已发布模板（两者只能选一个）。"
        "文档还没有完整解析结果时先解析。默认立即返回 202；带 `Prefer: wait=N` 时窗口内完成返回 200。"
        "成功后 result 给出每个审核点的结论、发现和原文依据。"
    ),
    responses=CREATE_REVIEW_JOB_RESPONSES,
)
async def create_review_job(
    request: Request, response: Response,
    files: Optional[List[UploadFile]] = File(None, description=_REVIEW_FILES),
    file_urls: Optional[List[str]] = Form(None, description=_REVIEW_FILE_URLS),
    document_ids: Optional[List[str]] = Form(None, description=_REVIEW_DOCUMENT_IDS),
    labels: Optional[str] = Form(None, description=_LABELS),
    template_code: Optional[str] = Form(None, description="已发布的审核模板编码；与 checks 二选一。"),
    checks: Optional[str] = Form(None, description=_CHECKS),
    instructions: Optional[str] = Form(None, description=_REVIEW_INSTRUCTIONS),
    document_labels: Optional[str] = Form(None, description=_DOCUMENT_LABELS),
    parse_mode: Optional[str] = Form(None, description=_SORTING_PARSE_MODE),
    prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_SUBMIT), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key", description=IDEMPOTENCY_KEY), _multipart: None = Depends(_require_multipart_content_type), user: CurrentUser = Depends(require_v1_platform_or_user()),
):
    if not user.tenant_id:
        raise AuthorizationError("请求没有有效的租户范围")
    await reject_forbidden_direct_fields(request)
    supplied = _supplied_documents(
        files, file_urls, document_ids,
        lambda count: f"一次最多审核 {MAX_REVIEW_DOCUMENTS} 份文档" if count > MAX_REVIEW_DOCUMENTS else None,
    )
    # 规则、标签和解析模式在落盘之前校验，请求写错时不留下文件。
    per_document_labels = _document_labels(labels, len(supplied))
    try:
        rules, template = await review_request_service.resolve_review_rules(
            tenant_id=user.tenant_id, template_code=template_code or None,
            checks=_parse_json_array(checks, "checks"), instructions=instructions,
            document_labels=_parse_json_array(document_labels, "document_labels"),
        )
    except sorting_request_service.SortingRequestError as exc:
        _raise_sorting_error(exc)
    _parse_options(parse_mode, None, None, None, None, None, None)
    return await _submit_documents_job(
        "review", response, user=user, files=files, file_urls=file_urls, document_ids=document_ids,
        labels=per_document_labels,
        admit=partial(review_request_service.admit_review, rules=rules, template=template),
        resource=_review_resource, parse_mode=parse_mode, prefer=prefer, idempotency_key=idempotency_key,
    )


@router.get(
    "/review-jobs/{id}",
    operation_id="get_review_job",
    openapi_extra={"x-ai-center-public": True},
    summary="查询审核任务",
    description="返回审核任务的状态；成功后 result 为各审核点的结论、发现和原文依据。任务未结束时响应带 Retry-After。",
    responses=GET_REVIEW_JOB_RESPONSES,
)
async def get_review_job(response: Response, id: str = Path(..., description="审核任务 ID，即提交响应里的 id"), prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_QUERY), user: CurrentUser = Depends(require_v1_platform_or_user())):
    return await _get_documents_job("review", response, id, prefer, user, _review_resource)


_COMPARE_ORDER = "顺序是原来的、新的"
_COMPARE_FILES = f"要比对的两个文件，{_COMPARE_ORDER}；与 file_urls、document_ids 三选一。"
_COMPARE_FILE_URLS = FILE_URLS + f"正好两个链接，{_COMPARE_ORDER}；与 files、document_ids 三选一。"
_COMPARE_DOCUMENT_IDS = f"两份已上传文档的 ID，{_COMPARE_ORDER}、不能相同；与 files、file_urls 三选一。"


@router.post(
    "/compare-jobs",
    operation_id="create_compare_job",
    openapi_extra={"x-ai-center-public": True},
    summary="提交比对任务",
    description=(
        "上传文档（files）、给出链接（file_urls）或指定已上传的文档（document_ids），找出两个版本之间改了什么。"
        "正好两份文档，第一份是原来的，第二份是新的。文档还没有完整解析结果时先解析。"
        "默认立即返回 202；带 `Prefer: wait=N` 时窗口内完成返回 200。"
        "成功后 result 给出每处改动（修改、新增、删除、移动）改前改后的文字和页面位置，标点改动单独列出。"
        "比对由程序逐字完成，不调用模型。"
    ),
    responses=CREATE_COMPARE_JOB_RESPONSES,
)
async def create_compare_job(
    request: Request, response: Response,
    files: Optional[List[UploadFile]] = File(None, description=_COMPARE_FILES),
    file_urls: Optional[List[str]] = Form(None, description=_COMPARE_FILE_URLS),
    document_ids: Optional[List[str]] = Form(None, description=_COMPARE_DOCUMENT_IDS),
    parse_mode: Optional[str] = Form(None, description=_SORTING_PARSE_MODE),
    prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_SUBMIT), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key", description=IDEMPOTENCY_KEY), _multipart: None = Depends(_require_multipart_content_type), user: CurrentUser = Depends(require_v1_platform_or_user()),
):
    if not user.tenant_id:
        raise AuthorizationError("请求没有有效的租户范围")
    await reject_forbidden_direct_fields(request)
    _supplied_documents(
        files, file_urls, document_ids,
        lambda count: None if count == 2 else "比对需要正好两份文档：第一份是原来的，第二份是新的",
    )
    _parse_options(parse_mode, None, None, None, None, None, None)
    return await _submit_documents_job(
        "compare", response, user=user, files=files, file_urls=file_urls, document_ids=document_ids,
        labels=[None, None], admit=review_request_service.admit_compare,
        resource=_documents_resource, parse_mode=parse_mode, prefer=prefer, idempotency_key=idempotency_key,
    )


@router.get(
    "/compare-jobs/{id}",
    operation_id="get_compare_job",
    openapi_extra={"x-ai-center-public": True},
    summary="查询比对任务",
    description="返回比对任务的状态；成功后 result 为两份文档之间的改动。任务未结束时响应带 Retry-After。",
    responses=GET_COMPARE_JOB_RESPONSES,
)
async def get_compare_job(response: Response, id: str = Path(..., description="比对任务 ID，即提交响应里的 id"), prefer: Optional[str] = Header(None, alias="Prefer", description=PREFER_QUERY), user: CurrentUser = Depends(require_v1_platform_or_user())):
    return await _get_documents_job("compare", response, id, prefer, user, _documents_resource)
