from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from loguru import logger
import os
import re

from services.base import run_sync
from services.grounding_render import GroundingRenderError, count_pages, render_highlighted_page
from services.supabase_service import supabase_service
from services.result_service import result_service
from api.dependencies.auth import get_current_user, CurrentUser
from api.exceptions import DocumentNotFoundError, FileNotFoundError, ProcessingError
from .helpers import raise_auth_or_processing_error

router = APIRouter()


async def _run_supabase(fn):
    return await run_sync(fn)


async def _attach_document_activity(items: List[Dict[str, Any]]) -> None:
    """为列表项附加活动信号：是否有解析结果、最近一次抽取（配置/时间）。

    documents.status 是 1.0 遗留字段且不再回写，列表的真实状态来自 results。
    聚合失败时静默降级（不附加 activity），不影响列表本身。
    """
    document_ids = [item["id"] for item in items if item.get("id")]
    if not document_ids:
        return

    try:
        parse_rows = await _run_supabase(
            lambda: supabase_service.client.table("results")
            .select("document_id, engine, created_at")
            .eq("sample_key", "parse")
            .in_("document_id", document_ids)
            .order("created_at", desc=True)
            .execute()
        )
    except Exception as e:
        logger.warning(f"解析信号查询失败（降级为不展示）: {e}")
        parse_rows = None

    try:
        # configuration_revisions 与 configurations 之间存在两条 FK 路径
        # （正向 configuration_id 与反向 current_revision_id），需显式指定关系消歧
        extract_rows = await _run_supabase(
            lambda: supabase_service.client.table("results")
            .select("document_id, created_at, processing_jobs!results_job_id_fkey(configuration_id), "
                    "configuration_revisions(configurations!configuration_revisions_configuration_id_fkey(code, name))")
            .eq("sample_key", "extract")
            .in_("document_id", document_ids)
            .order("created_at", desc=True)
            .execute()
        )
    except Exception as e:
        logger.warning(f"抽取信号查询失败（降级为不展示）: {e}")
        extract_rows = None

    latest_parse: Dict[str, Dict[str, Any]] = {}
    for row in (parse_rows.data if parse_rows else None) or []:
        document_id = row.get("document_id")
        if document_id and document_id not in latest_parse:
            latest_parse[document_id] = row

    latest_extract: Dict[str, Dict[str, Any]] = {}
    for row in (extract_rows.data if extract_rows else None) or []:
        document_id = row.get("document_id")
        if document_id and document_id not in latest_extract:
            latest_extract[document_id] = row

    # 用模板但改过字段的抽取不绑修订，只在任务上留 configuration_id（ADR-0015）；
    # 那一列没有外键，嵌套查询取不到名称，另查一次
    by_job = {
        document_id: (row.get("processing_jobs") or {}).get("configuration_id")
        for document_id, row in latest_extract.items() if not row.get("configuration_revisions")
    }
    configuration_ids = sorted({value for value in by_job.values() if value})
    configurations: Dict[str, Dict[str, Any]] = {}
    if configuration_ids:
        try:
            rows = await _run_supabase(
                lambda: supabase_service.client.table("configurations")
                .select("id, code, name").in_("id", configuration_ids).execute()
            )
            configurations = {row["id"]: row for row in rows.data or []}
        except Exception as e:
            logger.warning(f"抽取模板名查询失败（降级为不展示）: {e}")

    for item in items:
        parse = latest_parse.get(item["id"])
        extract = latest_extract.get(item["id"])
        revision = (extract or {}).get("configuration_revisions") or {}
        config = revision.get("configurations") or configurations.get(by_job.get(item["id"])) or {}
        item["activity"] = {
            "parsed": parse is not None,
            "parse_mode": ((parse or {}).get("engine") or {}).get("model_version"),
            "parsed_at": (parse or {}).get("created_at"),
            "last_extract_at": (extract or {}).get("created_at"),
            "last_extract_code": config.get("code"),
            "last_extract_name": config.get("name"),
        }


@router.get("/{document_id}/status")
async def get_document_status(
    document_id: str,
    user: CurrentUser = Depends(get_current_user)
):
    """
    获取文档处理状态（需要登录）
    
    使用 service_role 查询，手动验证用户权限：
    - 普通用户只能访问自己的文档
    - 租户管理员可以访问本租户所有文档
    - 超级管理员可以访问所有文档
    """
    try:
        result = await _run_supabase(
            lambda: supabase_service.client.table("documents").select("*").eq("id", document_id).execute()
        )
        document = result.data[0] if result.data else None
        
        if not document:
            raise DocumentNotFoundError(document_id)
        
        doc_user_id = document.get("user_id")
        doc_tenant_id = document.get("tenant_id")
        
        if user.is_super_admin():
            pass
        elif user.is_tenant_admin() and doc_tenant_id == user.tenant_id:
            pass
        elif doc_user_id != user.user_id:
            raise DocumentNotFoundError(document_id)
        
        return {
            "document_id": document_id,
            "status": document.get("status", "unknown"),
            "document_type": document.get("document_type"),
            "display_name": document.get("display_name"),
            "original_file_name": document.get("original_file_name"),
            "error_message": document.get("error_message"),
            "created_at": document.get("created_at"),
            "updated_at": document.get("updated_at"),
            "processed_at": document.get("processed_at")
        }
        
    except DocumentNotFoundError:
        raise
    except Exception as e:
        raise_auth_or_processing_error(e, "获取状态失败")


def _check_document_access(document: dict, user: CurrentUser, document_id: str):
    doc_user_id = document.get("user_id")
    doc_tenant_id = document.get("tenant_id")
    
    if user.is_super_admin():
        return
    if user.is_tenant_admin() and doc_tenant_id == user.tenant_id:
        return
    if doc_user_id == user.user_id:
        return
    
    raise DocumentNotFoundError(document_id)


@router.get("/{document_id}/parse-result")
async def get_document_parse_result(
    document_id: str,
    user: CurrentUser = Depends(get_current_user)
):
    """读取文档最近一次 Parse 产物供检查；不作为 Extract 输入。"""
    try:
        doc_result = await _run_supabase(
            lambda: supabase_service.client.table("documents").select("*").eq("id", document_id).execute()
        )
        document = doc_result.data[0] if doc_result.data else None

        if not document:
            raise DocumentNotFoundError(document_id)

        _check_document_access(document, user, document_id)

        row = await result_service.get_document_parse_result(
            document_id,
            tenant_id=document.get("tenant_id"),
        )
        if not row:
            raise HTTPException(status_code=404, detail="解析结果不存在")

        return {
            "success": True,
            "result_id": row.get("id"),
            "job_id": row.get("job_id"),
            "data": row.get("data") or {},
        }

    except (DocumentNotFoundError, HTTPException):
        raise
    except Exception as e:
        raise_auth_or_processing_error(e, "获取解析结果失败")


@router.get("/{document_id}/download")
async def download_document(
    document_id: str,
    user: CurrentUser = Depends(get_current_user)
):
    try:
        result = await _run_supabase(
            lambda: supabase_service.client.table("documents").select("*").eq("id", document_id).execute()
        )
        document = result.data[0] if result.data else None
        
        if not document:
            raise DocumentNotFoundError(document_id)
        
        _check_document_access(document, user, document_id)
        
        file_path = document.get("file_path")
        if not os.path.exists(file_path):
            raise FileNotFoundError(file_path)
        
        return FileResponse(
            path=file_path,
            filename=document.get("original_file_name", document.get("file_name")),
            media_type=document.get("mime_type", "application/octet-stream")
        )
        
    except (DocumentNotFoundError, FileNotFoundError):
        raise
    except Exception as e:
        raise_auth_or_processing_error(e, "下载失败")


@router.get("/{document_id}/pages/{page_no}/image", include_in_schema=False)
async def get_document_page_image(
    document_id: str,
    page_no: int,
    width: Optional[int] = Query(None, ge=64, le=1600, description="缩略图宽度（像素）"),
    user: CurrentUser = Depends(get_current_user)
):
    """渲染原件的一页（PNG，不画框），供控制台预览；只给登录用户，不进公开契约。"""
    if page_no < 1:
        raise HTTPException(status_code=422, detail="页号从 1 开始")
    try:
        result = await _run_supabase(
            lambda: supabase_service.client.table("documents").select("*").eq("id", document_id).execute()
        )
        document = result.data[0] if result.data else None

        if not document:
            raise DocumentNotFoundError(document_id)

        _check_document_access(document, user, document_id)

        if not document.get("file_path"):
            raise HTTPException(status_code=404, detail="原件不存在")
        try:
            png = await run_in_threadpool(render_highlighted_page, document["file_path"], page_no, [], width)
            page_count = await run_in_threadpool(count_pages, document["file_path"])
        except GroundingRenderError as exc:
            status = 404 if exc.code in {"source_file_missing", "page_out_of_range"} else 409
            raise HTTPException(status_code=status, detail=f"无法渲染该页: {exc.code}") from exc
        return Response(content=png, media_type="image/png", headers={
            "Cache-Control": "private, max-age=300", "X-Page-Count": str(page_count),
        })

    except (DocumentNotFoundError, HTTPException):
        raise
    except Exception as e:
        raise_auth_or_processing_error(e, "渲染失败")


@router.get("/")
async def list_documents(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    status: Optional[str] = None,
    document_type: Optional[str] = None,
    q: Optional[str] = Query(None, max_length=200, description="按文件名查找（不区分大小写）"),
    created_from: Optional[datetime] = Query(None, description="创建时间下限（含），ISO 8601"),
    created_to: Optional[datetime] = Query(None, description="创建时间上限（不含），ISO 8601"),
    activity: Optional[Literal["parsed", "extracted", "unparsed"]] = None,
    user: CurrentUser = Depends(get_current_user)
):
    """
    列出文档（需要登录）
    
    权限过滤：
    - 超级管理员可以看到所有文档
    - 租户管理员可以看到本租户的文档
    - 普通用户只能看到自己的文档
    """
    filters = (user, status, document_type, q, created_from, created_to, activity)
    try:
        query = supabase_service.client.table("documents").select(*_document_columns("*", activity))
        
        query = _apply_document_filters(query, *filters)
        
        
        offset = (page - 1) * limit
        result = await _run_supabase(
            lambda: query.order("created_at", desc=True).range(offset, offset + limit - 1).execute()
        )
        
        count_query = supabase_service.client.table("documents").select(
            *_document_columns("id", activity), count="exact"
        )
        
        count_query = _apply_document_filters(count_query, *filters)
        
        count_result = await _run_supabase(count_query.execute)
        
        total = count_result.count or 0

        items = result.data or []
        for item in items:
            item.pop("results", None)  # 只为筛选而内嵌，不属于列表项
        await _attach_document_activity(items)

        return {
            "items": items,
            "total": total,
            "page": page,
            "limit": limit,
            "has_more": (page * limit) < total
        }
        
    except Exception as e:
        logger.error(f"查询文档失败: {e}")
        raise_auth_or_processing_error(e, "查询失败")


# activity → (内嵌 results 的方式, sample_key)：inner 表示要有这类结果，left 表示要没有。
_ACTIVITY_FILTERS = {
    "parsed": ("inner", "parse"),
    "extracted": ("inner", "extract"),
    "unparsed": ("left", "parse"),
}


def _document_columns(columns: str, activity: Optional[str]) -> List[str]:
    if not activity:
        return [columns]
    return [columns, f"results!{_ACTIVITY_FILTERS[activity][0]}(id)"]


def _name_search_filter(text: str) -> str:
    """文件名子串匹配的 or 条件，用户输入只能当字面文本。

    用 imatch（正则）而不是 ilike：PostgREST 把 ilike 值里的 * 一律换成 %，无法转义。
    外层引号让逗号、括号不参与 PostgREST 的条件语法。
    """
    pattern = re.sub(r"([\\^$.|?*+()\[\]{}])", r"\\\1", text.replace("\x00", ""))
    quoted = '"' + pattern.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return ",".join(
        f"{column}.imatch.{quoted}"
        for column in ("display_name", "original_file_name", "file_name")
    )


def _apply_document_filters(
    query,
    user: CurrentUser,
    status: str | None,
    document_type: str | None,
    q: str | None,
    created_from: datetime | None,
    created_to: datetime | None,
    activity: str | None,
):
    if not user.is_super_admin():
        if user.is_tenant_admin() and user.tenant_id:
            query = query.eq("tenant_id", user.tenant_id)
        else:
            query = query.eq("user_id", user.user_id)
    if status:
        query = query.eq("status", status)
    if document_type:
        query = query.eq("document_type", document_type)
    if q:
        query = query.or_(_name_search_filter(q))
    if created_from:
        query = query.gte("created_at", created_from.isoformat())
    if created_to:
        query = query.lt("created_at", created_to.isoformat())
    if activity:
        mode, sample_key = _ACTIVITY_FILTERS[activity]
        query = query.eq("results.sample_key", sample_key)
        if mode == "left":
            query = query.is_("results", "null")
    return query


async def _delete_document_guarded(document_id: str, user: CurrentUser) -> dict:
    """原子删除（迁移 024 RPC）：租户锁内校验权限与活动占用后删除数据库行。"""
    result = await _run_supabase(
        lambda: supabase_service.client.rpc(
            "delete_document_guarded",
            {
                "p_document_id": document_id,
                "p_requester_id": user.user_id,
                "p_is_admin": user.is_tenant_admin(),
            },
        ).execute()
    )
    data = result.data or []
    row = data if isinstance(data, dict) else (data[0] if data else None)
    return row or {}


@router.delete("/{document_id}")
async def delete_document(
    document_id: str,
    user: CurrentUser = Depends(get_current_user)
):
    """
    删除文档（需要登录）。

    数据库删除由原子命令完成（活动任务占用时拒绝）；文件清理由数据库
    事务提交后执行，失败只记日志，不影响删除结果。
    """
    try:
        outcome = await _delete_document_guarded(document_id, user)
        status = outcome.get("out_status")

        if status == "not_found":
            raise DocumentNotFoundError(document_id)
        if status == "conflict":
            raise HTTPException(status_code=409, detail="文档正在处理中，暂不能删除")
        if status != "ok":
            raise ProcessingError("删除失败")

        file_path = outcome.get("out_file_path")
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError as file_err:
                logger.warning(f"删除文档文件失败（不影响数据库删除）: {file_path} - {file_err}")

        return {
            "document_id": document_id,
            "message": "文档删除成功"
        }

    except (DocumentNotFoundError, HTTPException):
        raise
    except Exception as e:
        raise_auth_or_processing_error(e, "删除失败")
