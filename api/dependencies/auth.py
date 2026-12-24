import asyncio
import hashlib
import hmac
import time
from uuid import UUID, NAMESPACE_URL, uuid5
from typing import Literal, Optional, Tuple, Dict, Any
from fastapi import Header
from pydantic import BaseModel
from loguru import logger
import jwt
from jwt import PyJWKClient

from services.base import run_sync
from services.supabase_service import supabase_service
from api.exceptions import AuthenticationError, AuthorizationError
from config.settings import settings

_PROFILE_CACHE_TTL_SECONDS = 60
_profile_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

_JWKS_KEY_LIFESPAN = 86400  # PyJWKClient 内部公钥缓存时长；遇到未知 kid 会自动重新拉取
_ASYMMETRIC_ALGORITHMS = ("ES256", "RS256")
_jwks_client: Optional[Tuple[str, PyJWKClient]] = None
_PLATFORM_SCOPES = frozenset({"parse", "extract", "jobs.read", "results.read"})

# 网关签名覆盖的身份头。顺序是名字的 ASCII 升序，改序会让已签发的签名全部失效。
_GATEWAY_SIGNED_HEADERS = (
    "x-ai-center-application-id",
    "x-ai-center-application-version-id",
    "x-ai-center-caller-id",
    "x-ai-center-invocation-id",
    "x-ai-center-scope",
    "x-ai-center-tenant-id",
)


def gateway_header_signature(secret: str, headers: Dict[str, str]) -> str:
    """HMAC-SHA256（十六进制小写）覆盖六个身份头。

    规范串是按 ``_GATEWAY_SIGNED_HEADERS`` 顺序的 ``name:stripped-value``，
    以换行连接，末尾不加换行。密钥只来自环境变量，不出现在请求里。
    """
    canonical = "\n".join(
        f"{name}:{(headers.get(name) or '').strip()}" for name in _GATEWAY_SIGNED_HEADERS
    )
    return hmac.new(
        secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _enforce_gateway_signature(
    presented: Optional[str],
    *,
    tenant_id: Optional[str],
    application_id: Optional[str],
    version_id: Optional[str],
    invocation_id: Optional[str],
    caller_id: Optional[str],
    raw_scope: Optional[str],
) -> None:
    """配置了共享密钥时，身份头必须带匹配签名，否则拒绝。

    密钥为空表示未启用（社区版 / 专业版维持现状）。密钥已配置但签名缺失、
    长度不对或内容不对，一律 401，不回落到用户 JWT。
    """
    secret = (settings.AI_CENTER_GATEWAY_SHARED_SECRET or "").strip()
    if not secret:
        return
    expected = gateway_header_signature(
        secret,
        {
            "x-ai-center-tenant-id": tenant_id or "",
            "x-ai-center-application-id": application_id or "",
            "x-ai-center-application-version-id": version_id or "",
            "x-ai-center-invocation-id": invocation_id or "",
            "x-ai-center-caller-id": caller_id or "",
            "x-ai-center-scope": raw_scope or "",
        },
    )
    candidate = presented.strip().lower() if isinstance(presented, str) else ""
    if len(candidate) != len(expected) or not hmac.compare_digest(expected, candidate):
        raise AuthenticationError("网关身份未通过校验")


class PlatformContext(BaseModel):
    """私网网关注入的调用上下文。

    这些 header 只应由部署方自己的网关写入。公开入口会清空它们。
    invocation_id 只用于模型归因（processing_jobs.platform_invocation_id）。
    """

    tenant_id: str
    application_id: str
    application_version_id: str
    invocation_id: str
    caller_id: str
    scopes: Tuple[str, ...] = ()


class CurrentUser(BaseModel):
    user_id: str
    token: str
    tenant_id: Optional[str] = None
    tenant_code: Optional[str] = None
    tenant_name: Optional[str] = None
    role: Literal["super_admin", "tenant_admin", "user"] = "user"
    display_name: Optional[str] = None
    platform_context: Optional[PlatformContext] = None

    class Config:
        arbitrary_types_allowed = True

    def is_super_admin(self) -> bool:
        return self.role == "super_admin"
    
    def is_tenant_admin(self) -> bool:
        return self.role in ("tenant_admin", "super_admin")
    
    def can_access_tenant(self, tenant_id: str) -> bool:
        if self.is_super_admin():
            return True
        return self.tenant_id == tenant_id


def _extract_bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization or not authorization.startswith("Bearer "):
        return None
    return authorization[7:].strip()


def _canonical_platform_user_id(raw_user_id: str) -> str:
    candidate = raw_user_id.removeprefix("caller-")
    try:
        return str(UUID(candidate))
    except (ValueError, AttributeError):
        return str(uuid5(NAMESPACE_URL, f"ai-center:caller:{raw_user_id}"))


async def _canonical_platform_tenant_id(raw_tenant_id: str) -> str:
    """按 tenants.ai_center_tenant_id 把网关租户映射到本库租户。

    未命中映射一律拒绝，不使用 header 里的原始字符串当租户。
    """
    result = await run_sync(
        lambda: supabase_service.client.table("tenants")
        .select("id")
        .eq("ai_center_tenant_id", raw_tenant_id)
        .limit(1)
        .execute()
    )
    row = (result.data or [None])[0]
    if not isinstance(row, dict) or not row.get("id"):
        raise AuthenticationError("网关租户未映射到 NeoFlow 租户")
    try:
        return str(UUID(str(row["id"])))
    except ValueError as exc:
        raise AuthenticationError("NeoFlow 租户标识不是 UUID") from exc


def require_platform_scope(scope: str):
    """私网能力调用。调用方身份由网关在入口之后注入，公开入口会清空这些 header。

    header 名保持现有接线（x-ai-center-*），不进入生成的 OpenAPI。
    ``AI_CENTER_GATEWAY_SHARED_SECRET`` 非空时，这些头还要带网关签名；
    签名对不上就拒绝，不能靠伪造头绕过网关。
    """
    if scope not in _PLATFORM_SCOPES:
        raise ValueError(f"unsupported platform scope: {scope}")

    async def _dependency(
        tenant_id: Optional[str] = Header(None, alias="x-ai-center-tenant-id", include_in_schema=False),
        application_id: Optional[str] = Header(None, alias="x-ai-center-application-id", include_in_schema=False),
        version_id: Optional[str] = Header(None, alias="x-ai-center-application-version-id", include_in_schema=False),
        invocation_id: Optional[str] = Header(None, alias="x-ai-center-invocation-id", include_in_schema=False),
        caller_id: Optional[str] = Header(None, alias="x-ai-center-caller-id", include_in_schema=False),
        raw_scope: Optional[str] = Header(None, alias="x-ai-center-scope", include_in_schema=False),
        gateway_signature: Optional[str] = Header(None, alias="x-ai-center-gateway-signature", include_in_schema=False),
    ) -> CurrentUser:
        _enforce_gateway_signature(
            gateway_signature,
            tenant_id=tenant_id,
            application_id=application_id,
            version_id=version_id,
            invocation_id=invocation_id,
            caller_id=caller_id,
            raw_scope=raw_scope,
        )
        values = (tenant_id, application_id, version_id, invocation_id, caller_id, raw_scope)
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise AuthenticationError("缺少有效的网关上下文")
        scopes = set(raw_scope.split())
        if not scopes.issubset(_PLATFORM_SCOPES):
            raise AuthorizationError("网关上下文包含不允许的 scope")
        if scope not in scopes:
            raise AuthorizationError(f"网关上下文缺少 scope: {scope}")
        return CurrentUser(
            user_id=_canonical_platform_user_id(caller_id),
            token="ai-center-private",
            tenant_id=await _canonical_platform_tenant_id(tenant_id),
            platform_context=PlatformContext(
                tenant_id=tenant_id.strip(),
                application_id=application_id.strip(),
                application_version_id=version_id.strip(),
                invocation_id=invocation_id.strip(),
                caller_id=caller_id.strip(),
                scopes=tuple(sorted(scopes)),
            ),
        )

    _dependency.__name__ = f"require_platform_{scope.replace('.', '_')}_scope"
    return _dependency


def require_platform_or_user_scope(scope: str):
    private_dependency = require_platform_scope(scope)

    async def _dependency(
        authorization: Optional[str] = Header(None),
        tenant_id: Optional[str] = Header(None, alias="x-ai-center-tenant-id", include_in_schema=False),
        application_id: Optional[str] = Header(None, alias="x-ai-center-application-id", include_in_schema=False),
        version_id: Optional[str] = Header(None, alias="x-ai-center-application-version-id", include_in_schema=False),
        invocation_id: Optional[str] = Header(None, alias="x-ai-center-invocation-id", include_in_schema=False),
        caller_id: Optional[str] = Header(None, alias="x-ai-center-caller-id", include_in_schema=False),
        raw_scope: Optional[str] = Header(None, alias="x-ai-center-scope", include_in_schema=False),
        gateway_signature: Optional[str] = Header(None, alias="x-ai-center-gateway-signature", include_in_schema=False),
    ) -> CurrentUser:
        values = (tenant_id, application_id, version_id, invocation_id, caller_id, raw_scope)
        if any(value is not None for value in values):
            return await private_dependency(
                tenant_id=tenant_id,
                application_id=application_id,
                version_id=version_id,
                invocation_id=invocation_id,
                caller_id=caller_id,
                raw_scope=raw_scope,
                gateway_signature=gateway_signature,
            )
        return await get_current_user(authorization)

    _dependency.__name__ = f"require_platform_or_user_{scope.replace('.', '_')}_scope"
    return _dependency


def require_v1_platform_or_user():
    """v1 capability identity dependency.

    v1 uses the gateway identity for tenancy and attribution, while scope is
    enforced by the public contract and therefore is intentionally ignored.
    """
    async def _dependency(
        authorization: Optional[str] = Header(None),
        tenant_id: Optional[str] = Header(None, alias="x-ai-center-tenant-id", include_in_schema=False),
        application_id: Optional[str] = Header(None, alias="x-ai-center-application-id", include_in_schema=False),
        version_id: Optional[str] = Header(None, alias="x-ai-center-application-version-id", include_in_schema=False),
        invocation_id: Optional[str] = Header(None, alias="x-ai-center-invocation-id", include_in_schema=False),
        caller_id: Optional[str] = Header(None, alias="x-ai-center-caller-id", include_in_schema=False),
        gateway_signature: Optional[str] = Header(None, alias="x-ai-center-gateway-signature", include_in_schema=False),
    ) -> CurrentUser:
        values = (tenant_id, application_id, version_id, invocation_id, caller_id)
        if any(value is not None for value in values):
            if any(not isinstance(value, str) or not value.strip() for value in values):
                raise AuthenticationError("缺少有效的网关上下文")
            _enforce_gateway_signature(
                gateway_signature,
                tenant_id=tenant_id,
                application_id=application_id,
                version_id=version_id,
                invocation_id=invocation_id,
                caller_id=caller_id,
                raw_scope="",
            )
            return CurrentUser(
                user_id=_canonical_platform_user_id(caller_id),
                token="ai-center-private",
                tenant_id=await _canonical_platform_tenant_id(tenant_id),
                platform_context=PlatformContext(
                    tenant_id=tenant_id.strip(),
                    application_id=application_id.strip(),
                    application_version_id=version_id.strip(),
                    invocation_id=invocation_id.strip(),
                    caller_id=caller_id.strip(),
                    scopes=(),
                ),
            )
        return await get_current_user(authorization)

    _dependency.__name__ = "require_v1_platform_or_user"
    return _dependency


def _get_jwks_client() -> Optional[PyJWKClient]:
    global _jwks_client
    url = settings.JWKS_URL
    if not url:
        return None
    if _jwks_client and _jwks_client[0] == url:
        return _jwks_client[1]
    client = PyJWKClient(url, cache_keys=True, lifespan=_JWKS_KEY_LIFESPAN)
    _jwks_client = (url, client)
    return client


async def warm_jwks_cache() -> None:
    client = _get_jwks_client()
    if client is None:
        return
    try:
        await asyncio.to_thread(client.fetch_data)
        logger.info("✓ JWKS 公钥已预热")
    except Exception as e:
        logger.warning(f"JWKS 预热失败（首个请求将重试）: {e}")


async def _extract_token_and_user_id(
    authorization: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    """
    从 Authorization header 提取 token，按 token alg 选择验签方式：

    - HS256：GoTrue 对称密钥（JWT_SECRET，适用于自建/本地部署）
    - ES256/RS256：Supabase 云项目 JWKS 公钥（JWKS_URL）

    对应密钥缺失或签名/有效期/aud 校验失败时一律返回 (None, None)，
    由调用方按未认证处理（fail closed）。
    """
    token = _extract_bearer_token(authorization)
    if not token:
        return None, None

    try:
        algorithm = jwt.get_unverified_header(token).get("alg") or ""
    except Exception as e:
        logger.warning(f"JWT 头部解析失败: {e}")
        return None, None

    try:
        if algorithm == settings.JWT_ALGORITHM:
            if not settings.JWT_SECRET:
                logger.error("JWT_SECRET 未配置，拒绝 Bearer token（fail closed）")
                return None, None
            payload = jwt.decode(
                token,
                settings.JWT_SECRET,
                algorithms=[settings.JWT_ALGORITHM],
                audience="authenticated",
            )
        elif algorithm in _ASYMMETRIC_ALGORITHMS:
            jwks_client = _get_jwks_client()
            if jwks_client is None:
                logger.error("JWKS_URL 未配置，拒绝非对称 Bearer token（fail closed）")
                return None, None
            signing_key = await asyncio.to_thread(
                jwks_client.get_signing_key_from_jwt, token
            )
            payload = jwt.decode(
                token,
                signing_key.key,
                algorithms=list(_ASYMMETRIC_ALGORITHMS),
                audience="authenticated",
            )
        else:
            logger.warning(f"不支持的 JWT 算法: {algorithm}")
            return None, None
    except Exception as e:
        logger.warning(f"JWT 验签失败: {e}")
        return None, None

    user_id = payload.get("sub")
    if not isinstance(user_id, str) or not user_id:
        logger.warning("JWT 校验通过但缺少 sub 声明")
        return None, None
    return token, user_id


async def get_current_user(
    authorization: Optional[str] = Header(None)
) -> CurrentUser:
    token, user_id = await _extract_token_and_user_id(authorization)
    
    if not token or not user_id:
        raise AuthenticationError()
    
    user_data = CurrentUser(user_id=user_id, token=token)
    
    try:
        now = time.monotonic()
        cached = _profile_cache.get(user_id)
        if cached and (now - cached[0]) < _PROFILE_CACHE_TTL_SECONDS:
            profile = cached[1]
        else:
            from services.tenant_service import tenant_service
            profile = await tenant_service.get_user_profile(user_id)
            if profile:
                _profile_cache[user_id] = (now, profile)
            logger.debug(f"获取用户 profile (DB): user_id={user_id}")
        
        if profile:
            if profile.get("access_quarantined"):
                raise AuthenticationError("账号租户绑定待管理员确认")
            user_data.tenant_id = profile.get("tenant_id")
            user_data.role = profile.get("role", "user")
            user_data.display_name = profile.get("display_name")
            
            tenant = profile.get("tenants")
            if tenant:
                user_data.tenant_code = tenant.get("code")
                user_data.tenant_name = tenant.get("name")
            
            if not user_data.tenant_id:
                logger.warning(f"用户 {user_id} 的 profile 存在但 tenant_id 为空，可能是注册时触发器未正确写入或前端未补写")
        else:
            logger.warning(f"用户 {user_id} 没有 profile 记录，可能是 handle_new_user 触发器未执行")
    except AuthenticationError:
        raise
    except Exception as e:
        logger.error(f"获取用户 profile 失败: user_id={user_id}, error={e}")
    
    return user_data


def invalidate_profile_cache(user_id: str) -> None:
    _profile_cache.pop(user_id, None)


async def get_optional_user(
    authorization: Optional[str] = Header(None)
) -> Optional[CurrentUser]:
    token, user_id = await _extract_token_and_user_id(authorization)
    
    if not token or not user_id:
        return None
    
    return CurrentUser(user_id=user_id, token=token)
