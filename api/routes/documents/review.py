from fastapi import APIRouter, Depends
from loguru import logger

from services.base import run_sync
from services.supabase_service import supabase_service
from api.dependencies.auth import get_current_user, CurrentUser
from api.exceptions import DocumentNotFoundError, ValidationError, ProcessingError
from .schemas import RenameRequest
from .query import _check_document_access

router = APIRouter()


async def _run_supabase(fn):
    return await run_sync(fn)


@router.put("/{document_id}/rename")
async def rename_document(
    document_id: str,
    request: RenameRequest,
    user: CurrentUser = Depends(get_current_user)
):
    try:
        if not request.display_name or not request.display_name.strip():
            raise ValidationError("显示名称不能为空")
        
        if len(request.display_name) > 255:
            raise ValidationError("显示名称不能超过255个字符")
        
        doc_result = await _run_supabase(
            lambda: supabase_service.client.table("documents").select("*").eq("id", document_id).execute()
        )
        document = doc_result.data[0] if doc_result.data else None
        
        if not document:
            raise DocumentNotFoundError(document_id)
        
        _check_document_access(document, user, document_id)
        
        await _run_supabase(
            lambda: supabase_service.client.table("documents").update({
                "display_name": request.display_name.strip()
            }).eq("id", document_id).execute()
        )
        
        logger.info(f"文档重命名: {document_id} -> {request.display_name}")
        
        return {
            "success": True,
            "message": "重命名成功",
            "document_id": document_id,
            "display_name": request.display_name.strip()
        }
        
    except (ValidationError, DocumentNotFoundError):
        raise
    except Exception as e:
        logger.bind(document_id=document_id).opt(exception=e).error("重命名失败")
        raise ProcessingError(f"重命名失败: {str(e)}")

