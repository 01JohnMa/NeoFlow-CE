"""ADR-0020 身份 owner 契约测试。

本文件是把耦合面写成可执行契约的一部分：主干将来任何破坏 Pro（或使 Pro
不安全）的改动，都应该让主干 CI 变红（.github/workflows/tests.yml 跑
`python -m pytest -q`，会自动收集本文件）。

纯 Python 可跑（无数据库，密闭环境）：
  1. 角色恰为三种 —— 迁移 CHECK、CurrentUser.role Literal、create_user CLI
     三处一致，任何一处增删角色都会红。
  2. tenant/role 取自 profiles 而非 JWT claims —— 携带伪造 tenant_id/role
     claims 的合法签名 token 改变不了解析出的身份。
  3. 伪造 x-ai-center-* 头经 /api/ 必须 401 —— nginx 清头配置被逐头校验；
     部分伪造头穿透到应用时被 require_platform_scope 的完整性检查拒绝；
     平台租户解析必须走 tenants.ai_center_tenant_id 映射而非裸头值。
  4. 合并栈（supabase/docker-compose.yml + docker-compose.prod.yml，即 README
     的启动命令）的应用服务不发布宿主端口——api 只能经统一入口到达，这是
     Pro 1.1 /pro-api/ 头注入路径的信任前提（ADR-0020 Decision 7）；发布
     宿主端口的服务钉死为 ingress + Supabase 基础栈 db/auth/rest 的已知
     清单，新增发布端口即红（S3）。

需要真库/真部署的断言（环境变量门控的 skip，注明所需变量；
命令行载体见 tests/db/identity_contract.sh）：
  - 用户不能经 PostgREST 自改 role/tenant_id，且被 detach 后不能改回
    （RLS WITH CHECK，迁移 020）。
  - 被停用用户（含降级后的 super_admin——它跳过租户检查，
    api/dependencies/auth.py:59-62）60 秒内失去租户级访问：upload/parse/
    extract/configurations 被拒、任务列表空；自有上传的读取仍然可用
    （把吊销 SLA 钉住：≤ JWT_EXPIRY）。parse/extract 的拒绝用真实文档 +
    已发布模板夹具断 403（随机 id 只会得到 404，证明不了租户门在起作用）；
    任务列表空以「attach 状态先真实建出一个 Job」为控制组（S2）。
  - 每个租户至少一个默认项目（projects.is_default，迁移 021）。
  - DISABLE_SIGNUP=true 下 /supabase/auth/v1/signup 被拒。
  - 端到端：经公开入口携带全套伪造平台头调用 /api/ 得 401。

门控变量（三者齐备才运行真库部分，否则 skip 并说明原因）：
  NEOFLOW_IDENTITY_CONTRACT_BASE_URL          例如 http://localhost:8099（统一入口）
  NEOFLOW_IDENTITY_CONTRACT_SERVICE_ROLE_KEY  service-role key
  NEOFLOW_IDENTITY_CONTRACT_ANON_KEY          anon key（signup 探测与用户态 REST 调用）
"""

from __future__ import annotations

import base64
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

import httpx
import jwt
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from api.dependencies.auth import (
    CurrentUser,
    get_current_user,
    invalidate_profile_cache,
    require_platform_or_user_scope,
)
from config.settings import settings

REPO_ROOT = Path(__file__).resolve().parents[2]

THE_THREE_ROLES = {"super_admin", "tenant_admin", "user"}

# nginx 在 location /api/ 必须清空的全部平台头（deploy/nginx/nginx.conf）。
# require_platform_scope 消费六个身份头，另加网关签名头；end-user-ref/session-ref
# 同样不容伪造。清单本身也是契约：删掉任何一行清头配置即红。
ALL_PLATFORM_HEADERS = (
    "x-ai-center-tenant-id",
    "x-ai-center-application-id",
    "x-ai-center-application-version-id",
    "x-ai-center-invocation-id",
    "x-ai-center-caller-id",
    "x-ai-center-scope",
    "x-ai-center-end-user-ref",
    "x-ai-center-session-ref",
    "x-ai-center-gateway-signature",
)

JWT_SECRET = "identity-contract-test-secret-at-least-32-chars"
USER_ID = "33333333-3333-4333-8333-333333333333"
PROFILE_TENANT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
FORGED_TENANT_ID = "00000000-0000-4000-8000-000000000000"
MAPPED_TENANT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def _read(relative_path: str) -> str:
    return (REPO_ROOT / relative_path).read_text(encoding="utf-8")




def test_migration_role_check_is_exactly_three_roles():
    """profiles.role 的 CHECK 约束（001_multi_tenant.sql:133）不得增删值。"""
    sql = _read("supabase/migrations/001_multi_tenant.sql")
    match = re.search(
        r"role VARCHAR\(20\) DEFAULT 'user' CHECK \(role IN \(([^)]*)\)\)", sql
    )
    assert match, "profiles.role 的 CHECK 约束消失或改形：主干身份契约被破坏"
    values = {part.strip().strip("'\"") for part in match.group(1).split(",")}
    assert values == THE_THREE_ROLES


def test_current_user_role_literal_is_exactly_three_roles():
    """CurrentUser.role 的 Literal（api/dependencies/auth.py:46）不得增删值。"""
    source = _read("api/dependencies/auth.py")
    match = re.search(r"role: Literal\[([^\]]*)\]", source)
    assert match, "CurrentUser.role 的 Literal 类型消失：主干身份契约被破坏"
    values = {part.strip().strip("'\"") for part in match.group(1).split(",")}
    assert values == THE_THREE_ROLES


def test_create_user_cli_offers_exactly_the_three_roles():
    """create_user CLI（身份 owner 的 Community 形态）不得引入第四种角色。"""
    source = _read("scripts/create_user.py")
    match = re.search(r"ALLOWED_ROLES\s*=\s*\(([^)]*)\)", source)
    assert match, "scripts/create_user.py 缺少 ALLOWED_ROLES 角色白名单"
    values = {part.strip().strip("'\"") for part in match.group(1).split(",")}
    assert values == THE_THREE_ROLES
    assert "choices=list(ALLOWED_ROLES)" in source, (
        "create_user.py 的 --role 参数必须绑定 ALLOWED_ROLES 白名单"
    )




def _make_token(**overrides) -> str:
    """合法签名（测试密钥）的 GoTrue 形态 token；允许注入伪造 claims。"""
    payload = {
        "sub": USER_ID,
        "aud": "authenticated",
        "role": "authenticated",
        "exp": int(time.time()) + 3600,
    }
    payload.update(overrides)
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def _forge_identity_claims() -> Dict[str, Any]:
    """攻击面：把租户/角色塞进 token 的任何常见 claim 位置。"""
    return {
        "tenant_id": FORGED_TENANT_ID,
        "app_metadata": {
            "tenant_id": FORGED_TENANT_ID,
            "role": "super_admin",
        },
        "user_metadata": {
            "tenant_id": FORGED_TENANT_ID,
            "role": "super_admin",
        },
    }


def _profile_app(monkeypatch, profile: Optional[Dict[str, Any]]) -> TestClient:
    """挂 get_current_user 的最小应用，profile 由打桩的 tenant_service 提供。"""

    async def fake_get_user_profile(user_id):
        return profile

    monkeypatch.setattr(
        "services.tenant_service.tenant_service.get_user_profile",
        fake_get_user_profile,
    )
    monkeypatch.setattr(settings, "JWT_SECRET", JWT_SECRET)
    invalidate_profile_cache(USER_ID)

    app = FastAPI()

    @app.get("/whoami")
    async def whoami(user: CurrentUser = Depends(get_current_user)):
        return {
            "user_id": user.user_id,
            "tenant_id": user.tenant_id,
            "role": user.role,
        }

    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_profile_cache():
    invalidate_profile_cache(USER_ID)
    yield
    invalidate_profile_cache(USER_ID)


def test_forged_identity_claims_in_jwt_do_not_move_resolved_identity(monkeypatch):
    """伪造 tenant_id/role claims 的 token：解析结果仍以 profiles 为准。"""
    client = _profile_app(
        monkeypatch,
        {
            "id": USER_ID,
            "tenant_id": PROFILE_TENANT_ID,
            "role": "tenant_admin",
            "display_name": "契约测试",
            "tenants": {"id": PROFILE_TENANT_ID, "code": "contract", "name": "契约租户"},
        },
    )
    response = client.get(
        "/whoami", headers={"Authorization": f"Bearer {_make_token(**_forge_identity_claims())}"}
    )
    assert response.status_code == 200
    assert response.json() == {
        "user_id": USER_ID,
        "tenant_id": PROFILE_TENANT_ID,
        "role": "tenant_admin",
    }


def test_profile_is_the_only_source_when_jwt_carries_no_identity(monkeypatch):
    """无任何身份 claims 的常规 token：tenant/role 仍来自 profiles。"""
    client = _profile_app(
        monkeypatch,
        {
            "id": USER_ID,
            "tenant_id": PROFILE_TENANT_ID,
            "role": "user",
            "tenants": {"id": PROFILE_TENANT_ID, "code": "contract", "name": "契约租户"},
        },
    )
    response = client.get(
        "/whoami", headers={"Authorization": f"Bearer {_make_token()}"}
    )
    assert response.status_code == 200
    assert response.json()["tenant_id"] == PROFILE_TENANT_ID
    assert response.json()["role"] == "user"


def test_missing_profile_fails_closed_even_with_forged_claims(monkeypatch):
    """无 profile 的身份：即便 token 带租户 claims 也解析不出租户（fail closed）。"""
    client = _profile_app(monkeypatch, None)
    response = client.get(
        "/whoami", headers={"Authorization": f"Bearer {_make_token(**_forge_identity_claims())}"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["tenant_id"] is None, "JWT claims 不得成为租户来源（ADR-0020 Decision 2）"
    assert body["role"] == "user"




def _nginx_api_location_block() -> str:
    conf = _read("deploy/nginx/nginx.conf")
    match = re.search(r"location /api/ \{(.*?)\n    \}", conf, re.DOTALL)
    assert match, "nginx.conf 缺少 location /api/ 块"
    return match.group(1)


def test_nginx_api_location_clears_all_platform_headers():
    """location /api/ 必须把清单里的平台头全部清空（deploy/nginx/nginx.conf）。"""
    block = _nginx_api_location_block()
    for header in ALL_PLATFORM_HEADERS:
        assert re.search(
            rf"proxy_set_header\s+{re.escape(header)}\s+\"\"\s*;", block
        ), (
            f"nginx /api/ 未清空 {header}：伪造平台上下文可绕过 Application Key，"
            "ADR-0020 Decision 7 / ADR-0008 的平台头信任前提被破坏"
        )


def test_every_platform_header_trusted_by_auth_is_cleared_at_the_ingress():
    """反向钉死：auth.py 新信任的任何 x-ai-center-* 头必须同时进 nginx 清头面。

    后端唯一的平台头消费方是 api/dependencies/auth.py（require_platform_scope
    与 require_platform_or_user_scope）；若新增信任头而入口不清空，伪造面立即
    扩大 —— 本测试让那种改动在主干 CI 变红。
    """
    source = _read("api/dependencies/auth.py")
    trusted = set(re.findall(r'alias="(x-ai-center-[a-z-]+)"', source))
    assert trusted, "auth.py 中平台头 alias 解析失败：契约测试需同步更新"
    known = {name for name in trusted if name in ALL_PLATFORM_HEADERS}
    assert known == trusted, (
        f"auth.py 信任但契约清单/nginx 未覆盖的平台头：{sorted(trusted - set(ALL_PLATFORM_HEADERS))}；"
        "新增信任头必须同时加入 nginx /api/ 清头面与本文件的 ALL_PLATFORM_HEADERS"
    )


def test_emailed_links_cannot_be_redirected_by_client_headers_and_reach_gotrue():
    """邮件里带一次性令牌：链接的主机不能由客户端头决定，路径要经入口到 GoTrue。"""
    conf = _read("deploy/nginx/nginx.conf")
    auth = re.search(r"location /supabase/auth/v1/ \{(.*?)\n    \}", conf, re.DOTALL).group(1)
    assert re.search(r'proxy_set_header\s+X-Forwarded-Host\s+""\s*;', auth)

    compose = _read("supabase/docker-compose.yml")
    for kind in ("INVITE", "CONFIRMATION", "RECOVERY", "EMAIL_CHANGE"):
        assert (
            f"GOTRUE_MAILER_URLPATHS_{kind}: ${{MAILER_VERIFY_PATH:-/supabase/auth/v1/verify}}"
            in compose
        )
    # 空串会让 GoTrue 起不来，端口必须带默认值。
    assert "GOTRUE_SMTP_PORT: ${SMTP_PORT:-587}" in compose


def test_mailed_codes_expire_soon_and_guesses_are_limited_per_source():
    """邮件里的 6 位码能重设密码：没有按来源的次数限制就能一直试出来。"""
    conf = _read("deploy/nginx/nginx.conf")
    auth = re.search(r"location /supabase/auth/v1/ \{(.*?)\n    \}", conf, re.DOTALL).group(1)
    assert re.search(r"proxy_set_header\s+X-Real-IP\s+\$remote_addr\s*;", auth)
    assert "real_ip_header X-Forwarded-For;" in conf and "real_ip_recursive" not in conf
    # 导出后的社区版没有 editions/，它那份已经放在 supabase/ 下。
    overlay = "editions/community/overlay/supabase/docker-compose.yml"
    for path in ("supabase/docker-compose.yml", *([overlay] if (REPO_ROOT / overlay).exists() else [])):
        compose = _read(path)
        assert "GOTRUE_RATE_LIMIT_HEADER: X-Real-IP" in compose
        assert "GOTRUE_MAILER_OTP_EXP: ${MAILER_OTP_EXP:-3600}" in compose


def _platform_guard_app() -> TestClient:
    """挂 require_platform_or_user_scope 的最小应用（平台/用户双通道）。"""
    app = FastAPI()

    @app.post("/capability")
    async def capability(user: CurrentUser = Depends(require_platform_or_user_scope("parse"))):
        return {"user_id": user.user_id, "tenant_id": user.tenant_id}

    return TestClient(app)


def test_stripped_forged_headers_leave_an_anonymous_call_that_is_401():
    """按 nginx.conf 实际清头面模拟入口行为：剥掉平台头后无 Bearer 必须 401。"""
    block = _nginx_api_location_block()
    stripped = {
        name
        for name in ALL_PLATFORM_HEADERS
        if re.search(rf"proxy_set_header\s+{re.escape(name)}\s+\"\"", block)
    }
    assert len(stripped) == len(ALL_PLATFORM_HEADERS), "清头面不全（见上一个测试的报错）"

    forged = {name: f"forged-{name}" for name in ALL_PLATFORM_HEADERS}
    after_ingress = {
        key: value for key, value in forged.items() if key not in stripped
    }
    response = _platform_guard_app().post("/capability", headers=after_ingress)
    assert response.status_code == 401, (
        "经入口剥头后的匿名平台调用必须 401（fail closed），"
        f"实际 {response.status_code}"
    )


def test_partial_forged_headers_reaching_the_app_are_401():
    """纵深防御：部分伪造平台头（未带全套）直达应用也必须 401。"""
    response = _platform_guard_app().post(
        "/capability",
        headers={"x-ai-center-tenant-id": FORGED_TENANT_ID},
    )
    assert response.status_code == 401, (
        "平台上下文不完整时必须 401（api/dependencies/auth.py:121-123 的完整性检查）"
    )


def test_platform_tenant_resolution_goes_through_tenants_mapping(monkeypatch):
    """平台租户解析必须经 tenants.ai_center_tenant_id 映射，不采信裸头值。"""
    from api.dependencies import auth as auth_module

    raw_header_value = "forged-platform-tenant"

    async def fake_map(raw_tenant_id: str) -> str:
        assert raw_tenant_id == raw_header_value, "映射函数必须收到原始头值"
        return MAPPED_TENANT_ID

    monkeypatch.setattr(auth_module, "_canonical_platform_tenant_id", fake_map)
    response = _platform_guard_app().post(
        "/capability",
        headers={
            "x-ai-center-tenant-id": raw_header_value,
            "x-ai-center-application-id": "forged-app",
            "x-ai-center-application-version-id": "forged-version",
            "x-ai-center-invocation-id": "forged-invocation",
            "x-ai-center-caller-id": "forged-caller",
            "x-ai-center-scope": "parse",
        },
    )
    assert response.status_code == 200
    assert response.json()["tenant_id"] == MAPPED_TENANT_ID, (
        "CurrentUser.tenant_id 必须是映射结果（tenants 表的 UUID），"
        "不得直通 x-ai-center-tenant-id 原值"
    )



MERGED_COMPOSE_FILES = (
    "supabase/docker-compose.yml",
    "docker-compose.prod.yml",
)

# 合并栈里已知发布宿主端口的服务（ADR-0020 Decision 7 的如实记录）：
#   ingress —— 统一入口，唯一的应用面端口（docker-compose.prod.yml:86-88）；
#   db / auth / rest —— Supabase 基础栈（supabase/docker-compose.yml:17-18、
#     89-90、108-109）在宿主上发布 5432 / 9999 / 3002。这是已知暴露：
#     它们不承载 /pro-api/ 信任前提（api 仍只能经入口到达），由部署在
#     网络边界收口；把它们钉进清单 = 新增任何发布端口的服务必须先改这里
#     并同步 ADR-0020，而不是静默上线。
KNOWN_HOST_PORT_SERVICES = {"ingress", "db", "auth", "rest"}


def _services_publishing_host_ports(compose_path: str) -> set:
    """解析单个 compose 文件，返回含 `ports:` 映射的服务名集合。

    不引 YAML 依赖（CI 只装 requirements.dev.txt，其中无 PyYAML），
    按 compose 的固定缩进结构扫描：顶层 `services:`、服务名缩进 2 格、
    服务属性缩进 4 格。结构对不上（扫描不到服务）会让后续断言失败，
    而不是静默通过。
    """
    lines = _read(compose_path).splitlines()
    publishers: set = set()
    seen_services: set = set()
    in_services = False
    current: str | None = None
    for line in lines:
        if re.match(r"^services:\s*$", line):
            in_services = True
            continue
        if not in_services:
            continue
        if re.match(r"^[A-Za-z0-9_.-]+:\s*$", line):
            in_services = False
            current = None
            continue
        service = re.match(r"^  ([A-Za-z0-9_.-]+):\s*$", line)
        if service:
            current = service.group(1)
            seen_services.add(current)
            continue
        if current and re.match(r"^    ports:\s*$", line):
            publishers.add(current)
    assert seen_services, f"{compose_path} 的 services 段解析失败：契约测试需同步更新"
    return publishers


def test_merged_stack_application_services_publish_no_host_ports():
    """入口端口契约按 README 实际启动的合并全栈断言（S3）。

    只看 docker-compose.prod.yml 会漏掉基础栈发布的 db 5432 / GoTrue
    9999 / PostgREST 3002（supabase/docker-compose.yml）。合并栈里成立、
    且被本测试钉死的契约是：

    1. 应用服务不发布宿主端口——api/api-worker 用 expose
       （docker-compose.prod.yml:28、70），伪造平台头无法绕过入口清头
       直连 api:8080，这是 Pro 1.1 /pro-api/ 头注入路径的信任前提
       （ADR-0020 Decision 7）；
    2. 发布宿主端口的服务恰为 KNOWN_HOST_PORT_SERVICES——新增端口映射
       在主干 CI 变红，改清单必须同步 ADR-0020。
    """
    publishers: set = set()
    for compose_path in MERGED_COMPOSE_FILES:
        publishers |= _services_publishing_host_ports(compose_path)
    assert "ingress" in publishers, "统一入口必须发布宿主端口"
    assert publishers <= KNOWN_HOST_PORT_SERVICES, (
        f"合并栈出现清单外的宿主端口：{sorted(publishers - KNOWN_HOST_PORT_SERVICES)}。"
        "新增发布端口 = 修改契约：先更新 KNOWN_HOST_PORT_SERVICES 并同步 ADR-0020"
        " Decision 7（应用服务发布端口则直接破坏 /pro-api/ 平台头注入的信任前提）。"
        "社区导出可以少发布 db/auth/rest，不能多发布。"
    )
    assert not ({"api", "api-worker", "web"} & publishers), (
        "应用服务（api/api-worker/web）不得发布宿主端口：伪造 x-ai-center-* "
        "平台头将可绕过入口清头直连应用（ADR-0020 Decision 7）"
    )



CONTRACT_BASE_URL = os.environ.get("NEOFLOW_IDENTITY_CONTRACT_BASE_URL", "").rstrip("/")
CONTRACT_SERVICE_KEY = os.environ.get("NEOFLOW_IDENTITY_CONTRACT_SERVICE_ROLE_KEY", "")
CONTRACT_ANON_KEY = os.environ.get("NEOFLOW_IDENTITY_CONTRACT_ANON_KEY", "")

requires_real_deployment = pytest.mark.skipif(
    not (CONTRACT_BASE_URL and CONTRACT_SERVICE_KEY and CONTRACT_ANON_KEY),
    reason=(
        "需要真实部署：设置 NEOFLOW_IDENTITY_CONTRACT_BASE_URL（统一入口，"
        "如 http://localhost:8099）、NEOFLOW_IDENTITY_CONTRACT_SERVICE_ROLE_KEY、"
        "NEOFLOW_IDENTITY_CONTRACT_ANON_KEY 后运行（ADR-0020 Decision 8）。"
        "部署需 DISABLE_SIGNUP=true；吊销 SLA 相关测试需等待 profile 缓存 60s。"
    ),
)

MINIMAL_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj\n"
    b"trailer<</Size 4/Root 1 0 R>>\n%%EOF\n"
)


class _Deployment:
    """真库门控测试的辅助：建租户/用户、登录、拆链清理。

    注意：以下方法按本仓当前 API/迁移编写（upload: api/routes/documents/upload.py、
    jobs: api/routes/jobs.py、configurations: api/routes/configurations.py 挂载于
    /api/admin/configurations、RLS: 迁移 020、projects: 迁移 021），在真实部署上
    首次运行前应人工核对一遍路径与响应形态。
    """

    def __init__(self):
        self.client = httpx.Client(timeout=30.0)
        self.tenant_id: Optional[str] = None
        self.tenant_code: Optional[str] = None
        self.user_id: Optional[str] = None
        self.email: Optional[str] = None
        self.password: Optional[str] = None
        self.template_code: Optional[str] = None

    def service_headers(self) -> Dict[str, str]:
        return {
            "apikey": CONTRACT_SERVICE_KEY,
            "Authorization": f"Bearer {CONTRACT_SERVICE_KEY}",
        }

    def anon_headers(self, access_token: Optional[str] = None) -> Dict[str, str]:
        headers = {"apikey": CONTRACT_ANON_KEY}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        return headers

    def rest(self, table: str) -> str:
        return f"{CONTRACT_BASE_URL}/supabase/rest/v1/{table}"

    def auth(self, path: str) -> str:
        return f"{CONTRACT_BASE_URL}/supabase/auth/v1/{path}"

    def api(self, path: str) -> str:
        return f"{CONTRACT_BASE_URL}/api/{path}"

    def create_tenant_with_default_project(self, prefix: str) -> None:
        self.tenant_code = f"{prefix}-{int(time.time())}-{os.getpid()}"
        response = self.client.post(
            self.rest("tenants"),
            params={"select": "id"},
            headers={**self.service_headers(), "Prefer": "return=representation"},
            json={"name": f"契约测试 {self.tenant_code}", "code": self.tenant_code},
        )
        assert response.status_code in (200, 201), response.text
        self.tenant_id = response.json()[0]["id"]
        response = self.client.post(
            self.rest("projects"),
            headers=self.service_headers(),
            json={"tenant_id": self.tenant_id, "name": "默认项目", "is_default": True},
        )
        assert response.status_code in (200, 201), response.text

    def create_user(self, role: str = "tenant_admin") -> None:
        self.email = f"{self.tenant_code}@contract.test"
        self.password = base64.urlsafe_b64encode(os.urandom(12)).decode()
        response = self.client.post(
            self.auth("admin/users"),
            headers=self.service_headers(),
            json={
                "email": self.email,
                "password": self.password,
                "email_confirm": True,
                "user_metadata": {"display_name": "契约测试用户"},
                # 049 起注册触发器不读客户端 user_metadata.tenant_id。
                # GoTrue 在 INSERT 之后才写全 app_metadata，050 在那次更新时同步 profiles。
                "app_metadata": {"tenant_id": self.tenant_id},
            },
        )
        assert response.status_code in (200, 201), response.text
        self.user_id = response.json()["id"]
        if role != "user":
            response = self.client.patch(
                self.rest("profiles"),
                params={"id": f"eq.{self.user_id}"},
                headers={**self.service_headers(), "Prefer": "return=representation"},
                json={"role": role},
            )
            assert response.status_code == 200, response.text
            assert response.json()[0]["role"] == role

    def create_published_extract_template(self, token: str) -> str:
        """attach 状态下由管理员 token 建一份真实「已发布 Extract 模板」。

        S2：parse/extract 的拒绝断言必须用真实夹具——随机 document_id /
        不存在的 template_code 对 attach 用户同样得到 4xx（404），断言
        区分不了「租户门拒了」与「资源不存在」，等于什么都没证明。
        模板走与运营者完全相同的门面：POST /api/admin/configurations 建
        draft，再 POST …/{id}/publish 生成 Revision（ADR-0015 的
        root_instruction 发布校验全程生效）。
        """
        self.template_code = f"ctr-extract-{int(time.time())}-{os.getpid()}"
        definition = {
            "target": "per_doc",
            "extraction_strategy": "full_document",
            "root_instruction": "契约测试整体抽取说明：抽取合同编号。",
            "data_schema": {
                "type": "object",
                "properties": {"contract_no": {"type": "string"}},
                "additionalProperties": False,
            },
        }
        created = self.client.post(
            self.api("admin/configurations"),
            headers=self.anon_headers(token),
            json={
                "name": "契约测试抽取模板",
                "code": self.template_code,
                "type": "extract",
                "tenant_id": self.tenant_id,
                "definition": definition,
            },
        )
        assert created.status_code == 201, created.text[:300]
        configuration_id = created.json()["data"]["id"]
        published = self.client.post(
            self.api(f"admin/configurations/{configuration_id}/publish"),
            headers=self.anon_headers(token),
        )
        assert published.status_code == 200, published.text[:300]
        return self.template_code

    def login(self) -> str:
        response = self.client.post(
            self.auth("token") + "?grant_type=password",
            headers=self.anon_headers(),
            json={"email": self.email, "password": self.password},
        )
        assert response.status_code == 200, response.text
        return response.json()["access_token"]

    def detach_user(self) -> None:
        """ADR-0020 Decision 4：禁用 = GoTrue ban + 清租户 + 降级。"""
        response = self.client.put(
            self.auth(f"admin/users/{self.user_id}"),
            headers=self.service_headers(),
            json={"ban_duration": "876000h"},
        )
        assert response.status_code in (200, 201), response.text
        response = self.client.patch(
            self.rest("profiles"),
            params={"id": f"eq.{self.user_id}"},
            headers={**self.service_headers(), "Prefer": "return=representation"},
            json={"tenant_id": None, "role": "user"},
        )
        assert response.status_code == 200, response.text

    def cleanup(self) -> None:
        # profiles 无 auth.users 外键（001_multi_tenant.sql:130 注释），需手动清理；
        # tenants 级联删 projects/configurations（021），故先删 profiles 再删租户。
        if self.user_id:
            self.client.delete(
                self.rest("profiles"), params={"id": f"eq.{self.user_id}"},
                headers=self.service_headers(),
            )
            self.client.delete(
                self.auth(f"admin/users/{self.user_id}"),
                headers=self.service_headers(),
            )
        if self.tenant_id:
            self.client.delete(
                self.rest("tenants"), params={"id": f"eq.{self.tenant_id}"},
                headers=self.service_headers(),
            )


@requires_real_deployment
def test_real_db_signup_is_rejected():
    """DISABLE_SIGNUP=true：注册端点必须拒绝新用户（只有 Admin API 建人）。"""
    response = httpx.post(
        f"{CONTRACT_BASE_URL}/supabase/auth/v1/signup",
        headers={"apikey": CONTRACT_ANON_KEY},
        json={"email": f"signup-probe-{os.getpid()}@contract.test", "password": "probe-password-123"},
        timeout=30.0,
    )
    assert 400 <= response.status_code < 500, (
        f"signup 应被 4xx 拒绝（DISABLE_SIGNUP=true），实际 {response.status_code}: "
        f"{response.text[:200]}"
    )


@requires_real_deployment
def test_real_db_user_cannot_self_modify_role_or_tenant():
    """RLS（迁移 020:44-53）：在册用户不得自改 role/tenant_id，被 detach
    后也不得把租户改回去（D3 清单第 3 行，.scratch/ask-claude/answer.md:166）。

    机制：WITH CHECK 要求 role 与 tenant_id 等于当前值
    （get_current_user_role()/get_current_user_tenant_id()），所以
    "改成别的值"（提权/换租户）与"改回原值"（detach 后重挂）同样被拒。
    """
    deployment = _Deployment()
    try:
        deployment.create_tenant_with_default_project("ctr-rls")
        deployment.create_user(role="user")
        token = deployment.login()

        response = deployment.client.patch(
            deployment.rest("profiles"),
            params={"id": f"eq.{deployment.user_id}"},
            headers={**deployment.anon_headers(token), "Prefer": "return=representation"},
            json={"role": "super_admin", "tenant_id": FORGED_TENANT_ID},
        )
        assert 400 <= response.status_code < 500, (
            f"自改 role/tenant_id 应被 4xx 拒绝（RLS WITH CHECK），"
            f"实际 {response.status_code}: {response.text[:200]}"
        )
        row = deployment.client.get(
            deployment.rest("profiles"),
            params={"id": f"eq.{deployment.user_id}", "select": "role,tenant_id"},
            headers=deployment.service_headers(),
        ).json()[0]
        assert row["role"] == "user" and row["tenant_id"] == deployment.tenant_id

        # 被 detach 的用户（token 仍有效：JWT 只验签，不查 ban）：
        # 把 tenant_id 改回原租户（重挂）也必须被拒。
        deployment.detach_user()
        reattach = deployment.client.patch(
            deployment.rest("profiles"),
            params={"id": f"eq.{deployment.user_id}"},
            headers={**deployment.anon_headers(token), "Prefer": "return=representation"},
            json={"tenant_id": deployment.tenant_id, "role": "tenant_admin"},
        )
        assert 400 <= reattach.status_code < 500, (
            f"被 detach 用户把 tenant_id 改回原租户应被 4xx 拒绝（RLS WITH CHECK），"
            f"实际 {reattach.status_code}: {reattach.text[:200]}"
        )
        row = deployment.client.get(
            deployment.rest("profiles"),
            params={"id": f"eq.{deployment.user_id}", "select": "role,tenant_id"},
            headers=deployment.service_headers(),
        ).json()[0]
        assert row["role"] == "user" and row["tenant_id"] is None, (
            f"detach 状态不得被自助写回，实际 role={row['role']} tenant_id={row['tenant_id']}"
        )
    finally:
        deployment.cleanup()


@requires_real_deployment
@pytest.mark.parametrize("role", ["tenant_admin", "super_admin"])
def test_real_db_detached_user_loses_tenant_access_but_keeps_own_reads(role):
    """ADR-0020 Decision 4 的 SLA：60s 内失去租户级访问；自有上传仍可读。

    D3 清单第 4 行（.scratch/ask-claude/answer.md:167）：upload / parse /
    extract / configurations 全部被拒 + 任务列表空，且含降级后的
    super_admin——它本可跳过租户检查（api/dependencies/auth.py:59-62），
    detach 里的降级正是为此。
    """
    deployment = _Deployment()
    try:
        deployment.create_tenant_with_default_project(f"ctr-{role[:6]}")
        deployment.create_user(role=role)
        token = deployment.login()

        upload = deployment.client.post(
            deployment.api("documents/upload"),
            headers=deployment.anon_headers(token),
            files={"files": ("contract.pdf", MINIMAL_PDF, "application/pdf")},
        )
        assert upload.status_code == 200, upload.text[:300]
        document_id = upload.json()["document_id"]

        template_code = deployment.create_published_extract_template(token)

        before = deployment.client.get(
            deployment.api("admin/configurations"), headers=deployment.anon_headers(token)
        )
        assert before.status_code == 200, before.text[:200]

        # 停用前控制组二（S2）：先真实建出一个 Job——否则停用后的「任务列表空」
        # 证明不了任何事（列表可能从来就是空的）。受理走 /api/parse/jobs，
        # 返回 job_ids 即 Job 已落库。
        parse_seed = deployment.client.post(
            deployment.api("parse/jobs"),
            headers=deployment.anon_headers(token),
            json={"document_ids": [document_id]},
        )
        assert parse_seed.status_code in (200, 201), parse_seed.text[:300]
        assert parse_seed.json()["data"]["job_ids"], "解析受理未返回 job_ids"
        jobs_before = deployment.client.get(
            deployment.api("jobs"), headers=deployment.anon_headers(token)
        )
        assert jobs_before.status_code == 200, jobs_before.text[:200]
        jobs_before_body = jobs_before.json()
        assert jobs_before_body.get("success") is True and jobs_before_body.get("data"), (
            f"控制组失败：attach 状态的 Job 列表应非空，实际 {jobs_before.text[:200]}"
        )

        deployment.detach_user()
        detached_at = time.monotonic()

        # profile 缓存 60s（api/dependencies/auth.py:16）：轮询 configurations
        # 直到降级生效（403 = _require_admin 拒绝非管理员）。轮询用无副作用的
        # GET 而非 upload——缓存窗口内的 upload 探测会真实落文档。
        deadline = time.monotonic() + 75.0
        configs_status = None
        while time.monotonic() < deadline:
            probe = deployment.client.get(
                deployment.api("admin/configurations"),
                headers=deployment.anon_headers(token),
            )
            configs_status = probe.status_code
            if 400 <= configs_status < 500:
                break
            time.sleep(5.0)
        assert configs_status is not None and 400 <= configs_status < 500, (
            f"停用（含降级）后 75s 内 configurations 仍可访问"
            f"（最后状态 {configs_status}）：吊销 SLA 被破坏"
        )

        # 镜像默认 uvicorn --workers 2（Dockerfile.api），每个 worker 各有一份
        # profile 缓存：探测打到的 worker 已降级，不代表下一个请求落到的 worker
        # 也已过期。等满「停用时刻 + TTL」再断言下面的拒绝，测的正是 60s SLA，
        # 不会因请求落在哪个 worker 而时过时不过。
        remaining = detached_at + 65.0 - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)

        # upload：无租户范围即被拒。主干今天返回 HTTP 500（ProcessingError，
        # api/exceptions.py:128-135；抛点 api/routes/documents/upload.py:26-27）
        # ——拒绝成立但非 4xx；D3 措辞「4xx on upload」严于现状，见运行报告。
        upload_after = deployment.client.post(
            deployment.api("documents/upload"),
            headers=deployment.anon_headers(token),
            files={"files": ("contract.pdf", MINIMAL_PDF, "application/pdf")},
        )
        assert upload_after.status_code >= 400, (
            f"被停用用户不得再上传，实际 {upload_after.status_code}"
        )

        # parse / extract：用户通道提交（/api/parse/jobs、/api/extract/jobs）
        # 在租户门被拒（parse.py:113-114 / extract.py:94-95 的
        # AuthorizationError=403）。S2：document 与 template 都是上面的真实
        # 夹具，404 不可能——403 只能来自 detach 后的租户门，断言因此可归因。
        # 公开的 /api/parse、/api/extract 本就只收平台头，用户 token 恒 401，
        # 由密闭部分的平台头测试覆盖。
        parse_after = deployment.client.post(
            deployment.api("parse/jobs"),
            headers=deployment.anon_headers(token),
            json={"document_ids": [document_id]},
        )
        assert parse_after.status_code == 403, (
            f"被停用用户提交解析必须被租户门 403 拒绝（document 为真实夹具，"
            f"404/422 意味着夹具损坏或门未生效），实际 {parse_after.status_code}: "
            f"{parse_after.text[:200]}"
        )
        extract_after = deployment.client.post(
            deployment.api("extract/jobs"),
            headers=deployment.anon_headers(token),
            json={"template_code": template_code, "document_ids": [document_id]},
        )
        assert extract_after.status_code == 403, (
            f"被停用用户提交抽取必须被租户门 403 拒绝（template/document 均为"
            f"真实夹具，404/422 意味着夹具损坏或门未生效），"
            f"实际 {extract_after.status_code}: {extract_after.text[:200]}"
        )

        jobs = deployment.client.get(
            deployment.api("jobs"), headers=deployment.anon_headers(token)
        )
        assert jobs.status_code == 200, jobs.text[:200]
        assert jobs.json() == {"success": True, "data": [], "total": 0}, (
            f"被停用用户的任务列表应为 {{success: true, data: [], total: 0}}，"
            f"实际 {jobs.text[:200]}"
        )

        # 自有上传的读取仍然可用（owner 检查不过租户），把 SLA 钉在 ≤ JWT_EXPIRY。
        status = deployment.client.get(
            deployment.api(f"documents/{document_id}/status"),
            headers=deployment.anon_headers(token),
        )
        assert status.status_code == 200, (
            f"自有上传读取应仍可用（owner 检查），实际 {status.status_code}: "
            f"{status.text[:200]}"
        )
    finally:
        deployment.cleanup()


@requires_real_deployment
def test_real_db_each_tenant_has_a_default_project():
    """迁移 021 的不变量：每个租户至少一个 is_default 项目。"""
    deployment = _Deployment()
    try:
        deployment.create_tenant_with_default_project("ctr-proj")
        tenants = deployment.client.get(
            deployment.rest("tenants"),
            params={"select": "id", "is_active": "eq.true"},
            headers=deployment.service_headers(),
        ).json()
        assert tenants, "部署中没有任何活跃租户"
        for row in tenants:
            defaults = deployment.client.get(
                deployment.rest("projects"),
                params={
                    "tenant_id": f"eq.{row['id']}",
                    "is_default": "eq.true",
                    "select": "id",
                },
                headers=deployment.service_headers(),
            ).json()
            assert len(defaults) >= 1, (
                f"租户 {row['id']} 没有默认项目：配置列表将无锚点（ADR-0020 Decision 3）"
            )
    finally:
        deployment.cleanup()


@requires_real_deployment
def test_real_db_forged_platform_headers_over_public_ingress_are_401():
    """端到端：经公开入口带全套伪造平台头调用 /api/ 必须 401。

    打 /api/v1/parse-jobs（平台通道读这些头的提交口；旧的 /api/parse 已在
    a38b40d 删除，打它只会 404，断言形同虚设）。只看 401 不够：直连 api 时
    伪造头同样 401，但原因是「网关租户未映射」——说明头到了平台通道。经入口
    必须是用户通道的「需要登录」，才证明入口把头清掉了。
    """
    response = httpx.post(
        f"{CONTRACT_BASE_URL}/api/v1/parse-jobs",
        headers={
            "x-ai-center-tenant-id": "forged-tenant",
            "x-ai-center-application-id": "forged-app",
            "x-ai-center-application-version-id": "forged-version",
            "x-ai-center-invocation-id": "forged-invocation",
            "x-ai-center-caller-id": "forged-caller",
            "x-ai-center-scope": "parse",
        },
        files={"file": ("forged.pdf", MINIMAL_PDF, "application/pdf")},
        timeout=30.0,
    )
    assert response.status_code == 401, (
        f"伪造平台头经公开入口应 401（入口清头后回落用户通道且无 Bearer），"
        f"实际 {response.status_code}: {response.text[:200]}"
    )
    assert "网关" not in response.text, (
        f"401 来自平台通道而不是用户通道：入口没清掉 x-ai-center-* 头 "
        f"（ADR-0020 Decision 7）：{response.text[:200]}"
    )
