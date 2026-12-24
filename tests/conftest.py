"""共享测试 fixture。"""

import os

import pytest
from fastapi.testclient import TestClient

# 密闭化：在任何 config.settings 导入前覆盖外部环境。
# 进程环境变量优先于 .env 文件（pydantic-settings 语义），因此仓库根的
# 真实 .env（生产 Supabase 项目）不会渗入测试进程；SUPABASE_URL 指向
# 死端口，未打桩的真实调用立即连接失败（fail closed），而不是打到生产库。
os.environ["SUPABASE_URL"] = "http://127.0.0.1:9"
os.environ["SUPABASE_ANON_KEY"] = "test-anon-key"
os.environ["SUPABASE_SERVICE_ROLE_KEY"] = "test-service-key"
os.environ["JWT_SECRET"] = "test-jwt-secret"
os.environ["JWKS_URL"] = ""
os.environ["LLM_API_KEY"] = "test-key"
os.environ["VLM_API_KEY"] = "test-key"
# 盖住仓库 .env 里可能存在的网关密钥，测试默认走「未配置」路径。
os.environ["AI_CENTER_GATEWAY_SHARED_SECRET"] = ""
# Per-call trace 的 DB 写入默认关闭；专门的 trace 测试显式打开并打桩 result_service。
os.environ["EXTRACT_TRACE_ENABLED"] = "false"
os.environ["EXTRACT_TRACE_OTEL_ENDPOINT"] = ""
os.environ["EXTRACT_TRACE_OTEL_PROJECT_ID"] = ""
os.environ["EXTRACT_TRACE_OTEL_SECRET_KEY"] = ""


USER_ID = "11111111-1111-4111-8111-111111111111"
TENANT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
DOCUMENT_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


@pytest.fixture(autouse=True)
def _fresh_probe_cache():
    """The list-probe answer cache lives for the process; no test may answer from an earlier test's probe."""
    from services import long_lists

    long_lists.clear_probe_cache()


async def _mock_current_user():
    from api.dependencies.auth import CurrentUser

    return CurrentUser(
        user_id=USER_ID,
        token="test-token",
        tenant_id=TENANT_ID,
        role="user",
    )


async def _user_channel_fallback(authorization=None):
    """require_platform_or_user_scope 的用户通道回退在 auth 模块内直接调用
    get_current_user（不经 FastAPI DI），dependency_overrides 够不着它；
    这里通过模块属性 patch 让假用户同时覆盖两条注入路径。"""
    return await _mock_current_user()


@pytest.fixture
def client(monkeypatch):
    from api.dependencies.auth import get_current_user
    from api.main import app

    monkeypatch.setattr(
        "api.dependencies.auth.get_current_user", _user_channel_fallback
    )
    app.dependency_overrides[get_current_user] = _mock_current_user
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def unauth_client():
    from api.main import app

    app.dependency_overrides.clear()
    with TestClient(app) as test_client:
        yield test_client
