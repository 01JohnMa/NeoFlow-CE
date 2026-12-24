"""审核的人工结论（review_decisions 表）：按 (任务, 审核点序号) 一条。"""

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from services.base import run_sync
from services.supabase_service import supabase_service


async def list_decisions(job_id: str) -> Dict[str, Dict[str, Any]]:
    """{审核点序号: {status, note, decided_by_name, decided_at}}。"""
    rows = (await run_sync(
        lambda: supabase_service.client.table("review_decisions").select("*").eq("job_id", job_id).execute()
    )).data or []
    names = await _display_names({row["decided_by"] for row in rows})
    return {str(row["check_no"]): _view(row, names) for row in rows}


async def save_decision(
    *, job_id: str, check_no: int, tenant_id: str, status: str, note: Optional[str], decided_by: str,
) -> Dict[str, Any]:
    row = {
        "job_id": job_id, "check_no": check_no, "tenant_id": tenant_id, "status": status, "note": note,
        "decided_by": decided_by, "decided_at": datetime.now(timezone.utc).isoformat(),
    }
    await run_sync(
        lambda: supabase_service.client.table("review_decisions").upsert(row, on_conflict="job_id,check_no").execute()
    )
    return _view(row, await _display_names({decided_by}))


async def delete_decision(job_id: str, check_no: int) -> None:
    await run_sync(
        lambda: supabase_service.client.table("review_decisions").delete().eq("job_id", job_id).eq("check_no", check_no).execute()
    )


async def _display_names(user_ids: set) -> Dict[str, Optional[str]]:
    if not user_ids:
        return {}
    rows = (await run_sync(
        lambda: supabase_service.client.table("profiles").select("id,display_name").in_("id", sorted(user_ids)).execute()
    )).data or []
    return {row["id"]: row.get("display_name") for row in rows}


def _view(row: Dict[str, Any], names: Dict[str, Optional[str]]) -> Dict[str, Any]:
    return {
        "status": row["status"],
        "note": row.get("note"),
        "decided_by_name": names.get(row["decided_by"]),
        "decided_at": row["decided_at"],
    }
