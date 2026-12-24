
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from contextlib import asynccontextmanager
from loguru import logger
import os
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.exceptions import AppException, CodedHTTPException, ProblemError
from config.settings import settings


from services.supabase_service import supabase_service
from api.routes import documents_router, health_router
from api.routes.health import health_check
from api.routes.tenants import router as tenants_router
from api.routes.configurations import router as configurations_router
from api.routes.jobs import router as jobs_router
from api.routes.reviews import router as reviews_router
from api.routes.parse import router as parse_router
from api.routes.extract import router as extract_router
from api.routes.sdk import router as sdk_router
from api.routes.public_v1 import router as public_v1_router


_V1_MULTIPART_SUBMISSIONS = frozenset({
    "/api/v1/parse-jobs",
    "/api/v1/parse-batches",
    "/api/v1/extract-jobs",
    "/api/v1/classify-jobs",
    "/api/v1/split-jobs",
    "/api/v1/review-jobs",
    "/api/v1/compare-jobs",
})


def _is_v1_multipart_submission(request: Request) -> bool:
    return request.method == "POST" and request.url.path in _V1_MULTIPART_SUBMISSIONS


def _is_multipart_content_type(request: Request) -> bool:
    return (request.headers.get("content-type") or "").lower().startswith("multipart/form-data")


logger.add(
    settings.LOG_FILE,
    rotation="10 MB",
    retention="7 days",
    level=settings.LOG_LEVEL
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("=" * 50)
    logger.info(f"正在启动 {settings.APP_NAME}...")
    logger.info("=" * 50)
    
    os.makedirs(settings.UPLOAD_FOLDER, exist_ok=True)
    os.makedirs(os.path.dirname(settings.LOG_FILE), exist_ok=True)
    logger.info(f"✓ 上传目录: {settings.UPLOAD_FOLDER}")
    
    try:
        await supabase_service.initialize()
        logger.info("✓ Supabase服务初始化成功")
    except Exception as e:
        logger.opt(exception=e).warning("Supabase服务初始化失败，请检查配置")

    from api.dependencies.auth import warm_jwks_cache
    await warm_jwks_cache()

    logger.info("=" * 50)
    logger.info(f"✓ {settings.APP_NAME} 启动完成")
    logger.info(f"  API文档: http://{settings.HOST}:{settings.PORT}/docs")
    logger.info(f"  健康检查: http://{settings.HOST}:{settings.PORT}/api/health")
    logger.info("=" * 50)
    
    yield
    
    logger.info("正在关闭服务...")
    logger.info("服务已关闭")


app = FastAPI(
    title=settings.APP_NAME,
    description="NeoFlow 智能文档处理平台",
    version="0.3.1",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health_router, prefix="/api", tags=["健康检查"])


@app.get("/health", tags=["健康检查"])
async def root_health_check():
    """Compatibility health endpoint for runtimes that probe the root path.

    AI Center Runtime 预检合同要求该端点返回 ``status == "ok"``；
    ``/api/health`` 保持业务语义的 ``"healthy"`` 不变。
    """
    result = await health_check()
    return {**result, "status": "ok"}


app.include_router(documents_router, prefix="/api/documents", tags=["文档处理"])
app.include_router(tenants_router, prefix="/api", tags=["用户资料"])
app.include_router(configurations_router, prefix="/api", tags=["配置管理"])
app.include_router(jobs_router, prefix="/api", tags=["任务与结果"])
app.include_router(reviews_router, prefix="/api", tags=["审核"])
app.include_router(parse_router, prefix="/api", tags=["解析能力"])
app.include_router(extract_router, prefix="/api", tags=["抽取能力"])
app.include_router(sdk_router, prefix="/api", tags=["AI模板生成"])
app.include_router(public_v1_router, prefix="/api/v1", tags=["AI Center v1"])


@app.exception_handler(AppException)
async def app_exception_handler(request, exc: AppException):
    logger.bind(app_code=exc.code, status_code=exc.status_code).warning("业务异常")
    if request.url.path.startswith("/api/v1/"):
        mapped_status = {
            "FILE_TOO_LARGE": 413,
            "INVALID_FILE_TYPE": 415,
            "INVALID_FILE_CONTENT": 415,
            "UNSUPPORTED_MERGE": 415,
            "EMPTY_FILE": 422,
            "VALIDATION_ERROR": 422,
        }.get(exc.code, exc.status_code)
        mapped_code = {
            "INVALID_FILE_TYPE": "UNSUPPORTED_MEDIA_TYPE",
            "INVALID_FILE_CONTENT": "UNSUPPORTED_MEDIA_TYPE",
            "UNSUPPORTED_MERGE": "UNSUPPORTED_MEDIA_TYPE",
            "EMPTY_FILE": "INVALID_INPUT",
            "VALIDATION_ERROR": "INVALID_INPUT",
        }.get(exc.code, exc.code)
        content = {
            "type": f"urn:ai-center:problem:{mapped_code.lower()}",
            "title": "请求失败",
            "status": mapped_status,
            "detail": str(exc.detail),
            "code": mapped_code,
        }
        content["status"] = mapped_status
        content["code"] = mapped_code
        content["type"] = f"urn:ai-center:problem:{mapped_code.lower()}"
        headers = dict(exc.headers or {})
        if mapped_status in (429, 503):
            headers.setdefault("Retry-After", "2")
        return JSONResponse(status_code=mapped_status, content=content, media_type="application/problem+json", headers=headers)
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": exc.detail,
            "code": exc.code,
            "status_code": exc.status_code
        }
    )


@app.exception_handler(ProblemError)
async def problem_error_handler(request: Request, exc: ProblemError):
    content = dict(exc.problem)
    content["status"] = exc.status_code
    code = str(content.get("code") or "INTERNAL_ERROR")
    content["code"] = code
    content["type"] = f"urn:ai-center:problem:{code.lower()}"
    headers = dict(exc.headers)
    if exc.status_code in (429, 503):
        headers.setdefault("Retry-After", "2")
    return JSONResponse(
        status_code=exc.status_code,
        content=content,
        media_type="application/problem+json",
        headers=headers,
    )


# v1 公开接口复用的旧逻辑会抛 HTTPException；按规格把有约定错误码的状态码映射过去。
_V1_HTTP_ERROR_CODES = {
    400: ("INVALID_INPUT", "请求参数无效"),
    413: ("FILE_TOO_LARGE", "文件过大"),
    415: ("UNSUPPORTED_MEDIA_TYPE", "不支持的媒体类型"),
    422: ("INVALID_INPUT", "请求参数无效"),
    500: ("INTERNAL_ERROR", "内部错误"),
}


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request, exc):
    if exc.status_code in (401, 403):
        logger.bind(status_code=exc.status_code).warning("HTTP异常")
    else:
        logger.bind(status_code=exc.status_code).warning(
            "HTTP异常 detail={}", exc.detail
        )
    if request.url.path.startswith("/api/v1/"):
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        if exc.status_code == 400 and _is_v1_multipart_submission(request) and _is_multipart_content_type(request):
            return JSONResponse(
                status_code=400,
                content={
                    "type": "urn:ai-center:problem:invalid_input",
                    "title": "请求体无法解析",
                    "status": 400,
                    "detail": "multipart 请求体无法解析",
                    "code": "INVALID_INPUT",
                },
                media_type="application/problem+json",
            )
        code, title = _V1_HTTP_ERROR_CODES.get(exc.status_code, ("HTTP_ERROR", "请求失败"))
        if isinstance(exc, CodedHTTPException):
            code, title = exc.code, exc.title
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "type": f"urn:ai-center:problem:{code.lower()}",
                "title": title,
                "status": exc.status_code,
                "detail": detail,
                "code": code,
            },
            media_type="application/problem+json",
            headers={**(exc.headers or {}), **({"Retry-After": "2"} if exc.status_code in (429, 503) else {})},
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": exc.detail,
            "code": "HTTP_ERROR",
            "status_code": exc.status_code
        }
    )


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/api/v1/"):
        if _is_v1_multipart_submission(request) and not _is_multipart_content_type(request):
            return JSONResponse(
                status_code=415,
                content={
                    "type": "urn:ai-center:problem:unsupported_media_type",
                    "title": "不支持的媒体类型",
                    "status": 415,
                    "detail": "提交接口只接受 multipart/form-data 请求体",
                    "code": "UNSUPPORTED_MEDIA_TYPE",
                },
                media_type="application/problem+json",
            )
        errors = {}
        for item in exc.errors():
            loc = item.get("loc") or ("request",)
            field = str(loc[-1])
            errors.setdefault(field, []).append(str(item.get("msg") or "参数无效"))
        return JSONResponse(
            status_code=422,
            content={
                "type": "urn:ai-center:problem:invalid_input",
                "title": "请求参数无效",
                "status": 422,
                "detail": "请求参数校验失败",
                "code": "INVALID_INPUT",
                "errors": errors,
            },
            media_type="application/problem+json",
        )
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


@app.exception_handler(Exception)
async def general_exception_handler(request, exc):
    logger.opt(exception=exc).error("未处理异常")
    if request.url.path.startswith("/api/v1/"):
        return JSONResponse(
            status_code=500,
            content={
                "type": "urn:ai-center:problem:internal_error",
                "title": "内部错误",
                "status": 500,
                "detail": "内部服务器错误",
                "code": "INTERNAL_ERROR",
            },
            media_type="application/problem+json",
        )
    return JSONResponse(
        status_code=500,
        content={
            "error": "内部服务器错误",
            "code": "INTERNAL_ERROR",
        }
    )


@app.get("/")
async def root():
    return {
        "app": settings.APP_NAME,
        "version": "0.3.1",
        "status": "running",
        "docs": "/docs",
        "health": "/api/health",
        "endpoints": {
            "upload": "POST /api/documents/upload",
            "status": "GET /api/documents/{document_id}/status",
            "parse": "POST /api/v1/parse-jobs",
            "parse_result": "GET /api/v1/parse-jobs/{id}/result"
        }
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "api.main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=settings.DEBUG
    )
