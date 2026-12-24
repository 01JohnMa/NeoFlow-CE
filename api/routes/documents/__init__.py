from fastapi import APIRouter

from .upload import router as upload_router
from .query import router as query_router
from .review import router as review_router

router = APIRouter()

router.include_router(upload_router, tags=["文档上传"])
router.include_router(query_router, tags=["文档查询"])
router.include_router(review_router, tags=["文档重命名"])
