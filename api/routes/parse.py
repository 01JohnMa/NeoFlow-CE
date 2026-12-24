"""Parse 能力内部受理入口。"""

from typing import List, Literal, Optional
import os

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from api.public_schemas import (
    AcceptedParseJobsResponse,
    PUBLIC_ERROR_RESPONSES,
)
from api.dependencies.auth import (
    CurrentUser,
    require_platform_or_user_scope,
)
from api.exceptions import AuthorizationError
from services.document_ingestion import ingest_document_files
from services.supabase_service import supabase_service
from services.parse_request_service import (
    ParseRequestError,
    normalize_document_ids,
    normalize_parse_options,
    normalize_target_pages,
    parse_request_service,
)

router = APIRouter(tags=["解析能力"])
_FORBIDDEN_DIRECT_FIELDS = frozenset({
    "configuration_id",
    "configuration_revision_id",
    "tenant_id",
    "department_id",
})


async def reject_forbidden_direct_fields(request: Request) -> None:
    """Reject internal selectors instead of silently ignoring extra form keys."""
    form = await request.form()
    query_params = getattr(request, "query_params", {})
    forbidden = sorted(
        _FORBIDDEN_DIRECT_FIELDS.intersection(
            set(form.keys()) | set(query_params.keys())
        )
    )
    if forbidden:
        raise HTTPException(
            status_code=422,
            detail=f"公共能力不接受内部字段: {', '.join(forbidden)}",
        )


async def save_uploaded_document(files: List[UploadFile], user: CurrentUser) -> dict:
    if not user.tenant_id:
        raise AuthorizationError("请求没有有效的租户范围")
    return await ingest_document_files(
        files, user_id=user.user_id, tenant_id=user.tenant_id
    )


async def _delete_uploaded_document(document_id: str, file_path: str) -> None:
    try:
        await supabase_service.delete_document(document_id)
    except Exception:
        pass
    try:
        if os.path.exists(file_path):
            os.remove(file_path)
    except OSError:
        pass


class ParsePageRangesModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_pages: Optional[str] = None


class CreateParseRequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_ids: List[str] = Field(min_length=1)
    parse_mode: Optional[Literal["pipeline", "vlm"]] = None
    language: Optional[str] = None
    enable_formula: Optional[bool] = None
    enable_table: Optional[bool] = None
    remove_watermark: Optional[bool] = None
    watermark_keywords: Optional[List[str]] = None
    page_ranges: Optional[ParsePageRangesModel] = None


_STATUS_TO_HTTP = {
    "ok": 201,
    "reused": 200,
    "conflict": 409,
    "limit_exceeded": 422,
    "invalid": 422,
    "not_found": 404,
    "forbidden": 403,
}


@router.post(
    "/parse/jobs",
    status_code=201,
    response_model=AcceptedParseJobsResponse,
    responses={
        **PUBLIC_ERROR_RESPONSES,
        200: {"description": "复用：幂等重放或活动执行复用，返回原 Job"},
    },
    operation_id="parse_batch",
    summary="批量提交解析",
)
async def create_parse_jobs(
    request: CreateParseRequestModel,
    response: Response,
    idempotency_key: Optional[str] = Header(
        None, alias="Idempotency-Key", description="同键同请求返回原 Job（终态后仍成立）"
    ),
    user: CurrentUser = Depends(require_platform_or_user_scope("parse")),
):
    """
    批量提交解析：一次请求为每个文档创建一个 Job，各自独立出结果。

    - 文档须已上传（document_id 来自此前 parse/extract 提交的返回）
    - 201 全部新建；200 复用（幂等重放 / 活动执行复用）；409 冲突；422 参数非法
    - 完成后用 get_parse_result 按 job_id 逐个取各文档的结果
    """
    if not user.tenant_id:
        raise AuthorizationError("当前用户未关联租户，无法提交解析")

    key = (idempotency_key or "").strip() or None

    try:
        document_ids = normalize_document_ids(request.document_ids)
        target_pages = normalize_target_pages(
            request.page_ranges.target_pages if request.page_ranges else None
        )
        options = normalize_parse_options(
            language=request.language,
            enable_formula=request.enable_formula,
            enable_table=request.enable_table,
            remove_watermark=request.remove_watermark,
            watermark_keywords=request.watermark_keywords,
        )
    except ParseRequestError as exc:
        raise HTTPException(status_code=422, detail=exc.message)

    result = await parse_request_service.admit(
        tenant_id=user.tenant_id,
        requester_id=user.user_id,
        is_admin=user.is_tenant_admin(),
        document_ids=document_ids,
        parse_mode=request.parse_mode,
        target_pages=target_pages,
        idempotency_key=key,
        options=options,
        platform_invocation_id=(
            user.platform_context.invocation_id if user.platform_context else None
        ),
    )

    status = result.get("status") or "invalid"
    http_status = _STATUS_TO_HTTP.get(status, 422)
    if http_status >= 400:
        raise HTTPException(
            status_code=http_status,
            detail=result.get("reason") or "解析提交失败",
        )

    response.status_code = http_status
    return {
        "success": True,
        "data": {
            "request_id": result.get("request_id"),
            "job_ids": result.get("job_ids") or [],
            "status": status,
            "reused": status == "reused",
            "reuse_reason": result.get("reason") if status == "reused" else None,
        },
    }
