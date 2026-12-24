from fastapi import APIRouter, UploadFile, File, Form, Depends
from typing import List, Optional
from loguru import logger

from api.dependencies.auth import get_current_user, CurrentUser
from api.exceptions import ProcessingError
from services.document_ingestion import ingest_document_files

router = APIRouter()


@router.post("/upload")
async def upload_document(
    files: List[UploadFile] = File(...),
    metadata: Optional[str] = Form(None),
    user: CurrentUser = Depends(get_current_user),
):
    """
    上传文档（需要登录；Document Ingestion，ADR-0012）

    - **files**: 一个或多个文件（PDF/图片/Word）；多个文件按提交顺序
      拼装为一份文档（图片转 PDF 页；Word 不参与拼装，需单独提交）
    - **metadata**: 额外的元数据（JSON字符串，可选）
    - 用户ID从JWT token中自动提取
    """
    if not user.tenant_id:
        raise ProcessingError("请求缺少有效租户范围")

    ingested = await ingest_document_files(
        files, user_id=user.user_id, tenant_id=user.tenant_id
    )
    logger.info(
        "文档已入库: {}, 用户: {}, 源文件数: {}",
        ingested["document_id"], user.user_id, ingested["source_file_count"],
    )
    return {
        "document_id": ingested["document_id"],
        "status": "uploaded",
        "message": "文档上传成功",
        "file_name": ingested["original_file_name"],
        "file_size": ingested["file_size"],
        "file_path": ingested["file_path"],
        "assembled": ingested["assembled"],
        "source_file_count": ingested["source_file_count"],
        "created_at": ingested["created_at"],
    }
