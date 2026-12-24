"""结果表：一个模板下每份文档最近一次抽取。"""

from typing import Any, Dict, List, Optional

from services.base import run_sync
from services.configuration_service import configuration_service
from services.jobs.ledger import status_for_stage
from services.supabase_service import supabase_service

# PostgREST 单次最多返回 1000 行；in_ 条件写在 URL 里，一次带太多 ID 会超长。
_ROW_PAGE = 1000
_ID_CHUNK = 100


def _chunks(values: List[str]) -> List[List[str]]:
    return [values[start:start + _ID_CHUNK] for start in range(0, len(values), _ID_CHUNK)]


async def _job_rows(tenant_id: str, revision_ids: List[str], created_by: Optional[str]) -> List[Dict[str, Any]]:
    """这些修订下的全部任务（新→旧），只取轻量列。"""
    rows: List[Dict[str, Any]] = []
    for chunk in _chunks(revision_ids):
        start = 0
        while True:
            query = (
                supabase_service.client.table("processing_jobs")
                .select("job_id,document_ids,status,created_at,error")
                .eq("tenant_id", tenant_id)
                .in_("configuration_revision_id", chunk)
            )
            if created_by:
                query = query.eq("created_by", created_by)
            query = query.order("created_at", desc=True).order("job_id", desc=True)
            batch = (await run_sync(query.range(start, start + _ROW_PAGE - 1).execute)).data or []
            rows.extend(batch)
            if len(batch) < _ROW_PAGE:
                break
            start += _ROW_PAGE
    rows.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    return rows


async def _document_names(tenant_id: str, document_ids: List[str]) -> Dict[str, str]:
    names: Dict[str, str] = {}
    for chunk in _chunks(document_ids):
        query = (
            supabase_service.client.table("documents")
            .select("id,display_name,original_file_name,file_name")
            .eq("tenant_id", tenant_id)
            .in_("id", chunk)
        )
        for row in (await run_sync(query.execute)).data or []:
            names[str(row["id"])] = (
                row.get("display_name") or row.get("original_file_name") or row.get("file_name") or ""
            )
    return names


async def _result_data(tenant_id: str, job_ids: List[str]) -> Dict[str, Any]:
    if not job_ids:
        return {}
    query = (
        supabase_service.client.table("results")
        .select("job_id,data")
        .eq("tenant_id", tenant_id)
        .eq("sample_key", "extract")
        .in_("job_id", job_ids)
    )
    return {str(row["job_id"]): row.get("data") for row in (await run_sync(query.execute)).data or []}


async def list_template_results(
    *,
    tenant_id: str,
    configuration_id: str,
    created_by: Optional[str],
    page: int,
    limit: int,
    q: Optional[str] = None,
) -> Dict[str, Any]:
    """返回 {data, total, active}；created_by 为空表示不限发起人。"""
    revision_ids = await configuration_service.list_revision_ids([configuration_id])
    latest: Dict[str, Dict[str, Any]] = {}
    for job in await _job_rows(tenant_id, revision_ids, created_by):
        document_id = next(iter(job.get("document_ids") or []), None)
        if document_id:
            latest.setdefault(str(document_id), job)

    names = await _document_names(tenant_id, list(latest))
    needle = (q or "").strip().casefold()
    rows = [
        {
            "job_id": str(job["job_id"]),
            "document_id": document_id,
            "document_name": names[document_id],
            "status": status_for_stage(job.get("status") or "queued"),
            "error": job.get("error"),
            "created_at": job.get("created_at"),
        }
        for document_id, job in latest.items()
        # 查不到名称的文档已被删除
        if document_id in names and needle in names[document_id].casefold()
    ]
    page_rows = rows[(page - 1) * limit:page * limit]
    data = await _result_data(tenant_id, [row["job_id"] for row in page_rows if row["status"] == "completed"])
    return {
        "data": [{**row, "data": data.get(row["job_id"])} for row in page_rows],
        "total": len(rows),
        "active": sum(row["status"] in ("queued", "processing") for row in rows),
    }
