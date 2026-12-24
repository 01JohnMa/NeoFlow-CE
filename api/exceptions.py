from fastapi import HTTPException
from typing import Any, Dict, Optional


class AppException(HTTPException):
    """
    基础业务异常
    
    所有业务异常应继承此类，提供：
    - code: 错误码（用于前端判断和国际化）
    - detail: 错误描述
    - status_code: HTTP 状态码
    """
    
    def __init__(
        self, 
        code: str, 
        detail: str, 
        status_code: int = 400,
        headers: Optional[Dict[str, str]] = None
    ):
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.code = code


class CodedHTTPException(HTTPException):
    """带公开错误码的 HTTPException：v1 接口按 code 返回 problem，旧接口的响应格式不变。"""

    def __init__(self, status_code: int, detail: str, *, code: str, title: str):
        super().__init__(status_code=status_code, detail=detail)
        self.code = code
        self.title = title


class ProblemError(Exception):
    """公开 v1 接口直接返回的 RFC 9457 problem。"""

    def __init__(
        self,
        problem: Dict[str, Any],
        status_code: int,
        headers: Optional[Dict[str, str]] = None,
    ):
        super().__init__(problem.get("detail") or problem.get("title") or "请求失败")
        self.problem = problem
        self.status_code = status_code
        self.headers = headers or {}


class AuthenticationError(AppException):
    
    def __init__(self, detail: str = "需要登录"):
        super().__init__(
            code="AUTH_REQUIRED",
            detail=detail,
            status_code=401
        )


class AuthorizationError(AppException):
    
    def __init__(self, detail: str = "无权访问此资源"):
        super().__init__(
            code="FORBIDDEN",
            detail=detail,
            status_code=403
        )


class DocumentNotFoundError(AppException):
    
    def __init__(self, document_id: str):
        super().__init__(
            code="DOC_NOT_FOUND",
            detail=f"文档不存在或无权访问: {document_id}",
            status_code=404
        )


class FileNotFoundError(AppException):
    
    def __init__(self, file_path: str = ""):
        detail = f"文件不存在: {file_path}" if file_path else "文件不存在"
        super().__init__(
            code="FILE_NOT_FOUND",
            detail=detail,
            status_code=404
        )


class ValidationError(AppException):
    
    def __init__(self, detail: str):
        super().__init__(
            code="VALIDATION_ERROR",
            detail=detail,
            status_code=400
        )


class FileTypeError(AppException):
    
    def __init__(self, allowed_types: str):
        super().__init__(
            code="INVALID_FILE_TYPE",
            detail=f"不支持的文件类型。支持: {allowed_types}",
            status_code=400
        )


class FileSizeError(AppException):

    def __init__(self, max_size_mb: float, scope: str = "文件"):
        super().__init__(
            code="FILE_TOO_LARGE",
            detail=f"{scope}太大。最大: {max_size_mb:.1f}MB",
            status_code=400
        )


class FileContentMismatchError(AppException):

    def __init__(self, filename: str, declared: str, detected: str):
        super().__init__(
            code="INVALID_FILE_CONTENT",
            detail=f"文件内容与扩展名不符: {filename}（声明 {declared}，检测到 {detected}）",
            status_code=400
        )


class EmptyFileError(AppException):

    def __init__(self, filename: str):
        super().__init__(
            code="EMPTY_FILE",
            detail=f"文件为空: {filename}",
            status_code=400
        )


class UnmergeableFileError(AppException):
    """不可合并的格式出现在多文件提交里（ADR-0012：Office 不参与拼装）"""

    def __init__(self, filenames: list):
        super().__init__(
            code="UNSUPPORTED_MERGE",
            detail=f"以下文件无法与其他文件合并上传，请单独提交: {', '.join(filenames)}",
            status_code=400
        )


class ProcessingError(AppException):
    
    def __init__(self, detail: str):
        super().__init__(
            code="PROCESSING_FAILED",
            detail=detail,
            status_code=500
        )
