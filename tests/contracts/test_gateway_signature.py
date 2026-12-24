"""内部版网关签名：伪造的 x-ai-center-* 在密钥已配置时必须被拒绝。

密钥来自 AI_CENTER_GATEWAY_SHARED_SECRET。未配置时保持社区版 / 专业版
现状（完整身份头仍可建立平台上下文）；内部版在 ai-center.yaml 里把该
变量标为必填，因此内部部署不会停在未配置状态。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from pathlib import Path
from typing import Dict
from unittest.mock import AsyncMock, patch

import jwt
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from api.dependencies.auth import (
    CurrentUser,
    _GATEWAY_SIGNED_HEADERS,
    gateway_header_signature,
    get_current_user,
    invalidate_profile_cache,
    require_platform_or_user_scope,
)
from config.settings import settings

REPO_ROOT = Path(__file__).resolve().parents[2]

GATEWAY_SECRET = "test-gateway-shared-secret"
JWT_SECRET = "gateway-signature-test-jwt-secret-32ch"
USER_ID = "44444444-4444-4444-8444-444444444444"
PROFILE_TENANT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
MAPPED_TENANT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

IDENTITY_HEADERS = {
    "x-ai-center-tenant-id": "platform-tenant",
    "x-ai-center-application-id": "app-1",
    "x-ai-center-application-version-id": "ver-1",
    "x-ai-center-invocation-id": "inv-1",
    "x-ai-center-caller-id": "caller-99999999-9999-4999-8999-999999999999",
    "x-ai-center-scope": "parse",
}


def _sign(secret: str, headers: Dict[str, str]) -> str:
    """与 gateway_header_signature 对照的独立实现，锁住线上规范串。"""
    canonical = "\n".join(
        f"{name}:{headers[name].strip()}" for name in _GATEWAY_SIGNED_HEADERS
    )
    return hmac.new(
        secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _platform_app() -> TestClient:
    app = FastAPI()

    @app.post("/capability")
    async def capability(user: CurrentUser = Depends(require_platform_or_user_scope("parse"))):
        return {"user_id": user.user_id, "tenant_id": user.tenant_id, "role": user.role}

    return TestClient(app)


@pytest.fixture
def mapped_tenant(monkeypatch):
    async def fake_map(raw_tenant_id: str) -> str:
        assert raw_tenant_id == IDENTITY_HEADERS["x-ai-center-tenant-id"]
        return MAPPED_TENANT_ID

    monkeypatch.setattr(
        "api.dependencies.auth._canonical_platform_tenant_id", fake_map
    )


def test_signed_header_order_is_ascii_sorted():
    assert _GATEWAY_SIGNED_HEADERS == tuple(sorted(_GATEWAY_SIGNED_HEADERS))


def test_gateway_header_signature_matches_documented_canonical_form():
    assert gateway_header_signature(GATEWAY_SECRET, IDENTITY_HEADERS) == _sign(
        GATEWAY_SECRET, IDENTITY_HEADERS
    )


def test_spoofed_platform_headers_without_signature_are_rejected(monkeypatch, mapped_tenant):
    """密钥已配置时，没有签名、签名错误、或签过名又改头，一律 401。"""
    monkeypatch.setattr(settings, "AI_CENTER_GATEWAY_SHARED_SECRET", GATEWAY_SECRET)
    client = _platform_app()

    missing = client.post("/capability", headers=IDENTITY_HEADERS)
    assert missing.status_code == 401

    wrong = client.post(
        "/capability",
        headers={**IDENTITY_HEADERS, "x-ai-center-gateway-signature": "0" * 64},
    )
    assert wrong.status_code == 401

    swapped = dict(IDENTITY_HEADERS)
    swapped["x-ai-center-tenant-id"] = "other-tenant"
    stolen = client.post(
        "/capability",
        headers={
            **swapped,
            "x-ai-center-gateway-signature": _sign(GATEWAY_SECRET, IDENTITY_HEADERS),
        },
    )
    assert stolen.status_code == 401


def test_valid_gateway_signature_is_accepted(monkeypatch, mapped_tenant):
    monkeypatch.setattr(settings, "AI_CENTER_GATEWAY_SHARED_SECRET", GATEWAY_SECRET)
    response = _platform_app().post(
        "/capability",
        headers={
            **IDENTITY_HEADERS,
            "x-ai-center-gateway-signature": _sign(GATEWAY_SECRET, IDENTITY_HEADERS),
        },
    )
    assert response.status_code == 200
    assert response.json()["tenant_id"] == MAPPED_TENANT_ID


def test_unconfigured_secret_still_accepts_platform_headers(monkeypatch, mapped_tenant):
    """社区版 / 专业版不配置该密钥时，现有平台头路径保持可用。"""
    monkeypatch.setattr(settings, "AI_CENTER_GATEWAY_SHARED_SECRET", "")
    response = _platform_app().post("/capability", headers=IDENTITY_HEADERS)
    assert response.status_code == 200
    assert response.json()["tenant_id"] == MAPPED_TENANT_ID


def _admin_token() -> str:
    return jwt.encode(
        {
            "sub": USER_ID,
            "aud": "authenticated",
            "role": "authenticated",
            "exp": int(time.time()) + 3600,
        },
        JWT_SECRET,
        algorithm="HS256",
    )


def test_admin_configurations_jwt_path_ignores_gateway_secret(monkeypatch):
    """租户管理员 JWT 不依赖网关签名；伪造的平台头也不能打开配置接口。"""
    monkeypatch.setattr(settings, "AI_CENTER_GATEWAY_SHARED_SECRET", GATEWAY_SECRET)
    monkeypatch.setattr(settings, "JWT_SECRET", JWT_SECRET)

    async def fake_profile(user_id):
        return {
            "id": user_id,
            "tenant_id": PROFILE_TENANT_ID,
            "role": "tenant_admin",
            "display_name": "维护人员",
            "access_quarantined": False,
            "tenants": {"id": PROFILE_TENANT_ID, "code": "default", "name": "默认租户"},
        }

    monkeypatch.setattr(
        "services.tenant_service.tenant_service.get_user_profile", fake_profile
    )
    invalidate_profile_cache(USER_ID)

    from api.main import app

    app.dependency_overrides.clear()
    try:
        with patch("api.routes.configurations.configuration_service") as mock_svc:
            mock_svc.list_configurations = AsyncMock(return_value=[])
            client = TestClient(app)
            forged = {
                **IDENTITY_HEADERS,
                "Authorization": f"Bearer {_admin_token()}",
            }
            listed = client.get("/api/admin/configurations", headers=forged)
            assert listed.status_code == 200
            assert listed.json() == []

            bare = client.get(
                "/api/admin/configurations",
                headers={"Authorization": f"Bearer {_admin_token()}"},
            )
            assert bare.status_code == 200

            signature = _sign(GATEWAY_SECRET, IDENTITY_HEADERS)
            platform_only = client.get(
                "/api/admin/configurations",
                headers={
                    **IDENTITY_HEADERS,
                    "x-ai-center-gateway-signature": signature,
                },
            )
            assert platform_only.status_code == 401
    finally:
        app.dependency_overrides.clear()
        invalidate_profile_cache(USER_ID)


AI_CENTER_MANIFEST = REPO_ROOT / "ai-center.yaml"


@pytest.mark.skipif(
    not AI_CENTER_MANIFEST.exists(),
    reason="ai-center.yaml 是公司 AI 中台部署清单，不随社区版出仓",
)
def test_internal_manifest_binds_api_to_loopback_and_requires_secret():
    text = AI_CENTER_MANIFEST.read_text(encoding="utf-8")
    assert re.search(r"(?m)^  bind_host:\s*127\.0\.0\.1\s*$", text), (
        "内部版宿主机端口必须绑在 127.0.0.1，不能发布到 0.0.0.0"
    )
    assert "0.0.0.0:" not in text
    assert re.search(
        r"- name: AI_CENTER_GATEWAY_SHARED_SECRET\n    required: false\n    sensitive: true\n",
        text,
    )


def test_example_env_documents_gateway_secret_as_placeholder():
    text = (REPO_ROOT / "env.example.txt").read_text(encoding="utf-8")
    if AI_CENTER_MANIFEST.exists():
        # 内部版示例必须给出占位符，提示运维替换
        assert (
            "AI_CENTER_GATEWAY_SHARED_SECRET=<replace-with-gateway-shared-secret>"
            in text
        )
    lines = [
        line for line in text.splitlines()
        if line.startswith("AI_CENTER_GATEWAY_SHARED_SECRET=")
    ]
    assert lines, "示例 env 必须列出 AI_CENTER_GATEWAY_SHARED_SECRET"
    for line in lines:
        value = line.split("=", 1)[1]
        # 社区版示例留空（不经网关），内部版用尖括号占位符；都不能是真实值
        assert value == "" or (value.startswith("<") and value.endswith(">"))
        assert "sk-" not in value
