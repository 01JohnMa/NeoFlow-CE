import re

from loguru import logger


def is_auth_error(error: Exception) -> bool:
    status_code = getattr(error, "status_code", None)
    response = getattr(error, "response", None)
    if status_code is None and response is not None:
        status_code = getattr(response, "status_code", None)
    if status_code == 401:
        return True

    error_str = str(error).lower()
    return bool(
        re.search(r"\b401\b", error_str)
        or "jwt" in error_str
        or "unauthorized" in error_str
        or "authentication" in error_str
        or "invalid token" in error_str
        or "token invalid" in error_str
        or "token expired" in error_str
    )


def raise_auth_or_processing_error(error: Exception, message: str) -> None:
    from api.exceptions import AuthenticationError, ProcessingError
    if is_auth_error(error):
        logger.warning(f"Token 认证失败，需要重新登录: {error}")
        raise AuthenticationError("登录已过期，请重新登录")
    raise ProcessingError(f"{message}: {str(error)}")
