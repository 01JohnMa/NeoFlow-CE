#!/usr/bin/env python3
"""通过 GoTrue Admin API 创建 NeoFlow 用户（ADR-0020 身份 owner 契约）。

Community 的身份 owner 是持有本 CLI 的运维者；Pro 服务端调用同一组 API。
租户在服务端解析：本脚本用 service-role 凭据按 --tenant-code 查出租户 UUID，
写入 GoTrue app_metadata，并再用 service role 更新 profiles.tenant_id。
自助注册写不了 app_metadata；迁移 049 起触发器忽略 user_metadata.tenant_id。

角色恒为 trunk 既有的三种（supabase/migrations/001_multi_tenant.sql:133、
api/dependencies/auth.py:46 的 Literal），本 CLI 不接受第四种角色。

本机（127.0.0.1 / localhost）可以用 http。其他主机必须 https，
否则 service-role 会以明文离开本机。只有显式 --allow-insecure-http 才放行远程 http。

公司 compose 若把 PostgREST / GoTrue 映射到本机，默认地址是
http://127.0.0.1:3002 与 http://127.0.0.1:9999。社区 compose 不映射这两个端口，
请改走统一入口 http://127.0.0.1:8099/supabase/rest/v1 与
http://127.0.0.1:8099/supabase/auth/v1。

    python scripts/create_user.py --email alice@example.com \
        --tenant-code default --role user \
        --rest-url http://127.0.0.1:8099/supabase/rest/v1 \
        --auth-url http://127.0.0.1:8099/supabase/auth/v1

在 compose 网络内（如 docker exec 进 API 容器）主机名不是本机，http 默认被拒绝。
容器之间没有 TLS 时显式加上 --allow-insecure-http，再传
--rest-url http://rest:3000 --auth-url http://auth:9999。
URL 也可用环境变量 SUPABASE_URL（rest 根）与 SUPABASE_AUTH_URL 覆盖；
凭据读 SUPABASE_SERVICE_ROLE_KEY（与 API 容器同源）。

未提供 --password 时生成随机密码，只在结尾打印一次；--email-confirm
默认置真（内网/受控部署免邮件回路）。
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
from typing import Any, Dict, Tuple
from urllib.parse import urlparse

import httpx

# 与 trunk 两处角色定义保持一致（迁移 CHECK 与 CurrentUser Literal）；
# 契约测试 tests/contracts/test_identity_contract.py 会校验本列表不得增删。
ALLOWED_ROLES = ("super_admin", "tenant_admin", "user")

DEFAULT_REST_URL = "http://localhost:3002"  # supabase/docker-compose.yml:109
DEFAULT_AUTH_URL = "http://localhost:9999"   # supabase/docker-compose.yml:89-90

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_REMOTE = 2


def _die(code: int, message: str) -> None:
    print(f"错误: {message}", file=sys.stderr)
    sys.exit(code)


def _require_secure_transport(url: str, *, allow_insecure: bool) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host and not parsed.username and not parsed.password:
        return
    if parsed.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"} and not parsed.username and not parsed.password:
        return
    if allow_insecure and parsed.scheme == "http" and host and not parsed.username and not parsed.password:
        return
    _die(
        EXIT_CONFIG,
        "非本机地址必须使用 https，避免明文发送 service-role。"
        "仅在明确接受明文传输时加 --allow-insecure-http",
    )


def _resolve_urls(args: argparse.Namespace) -> Tuple[str, str]:
    rest_url = args.rest_url or os.environ.get("SUPABASE_URL") or DEFAULT_REST_URL
    auth_url = args.auth_url or os.environ.get("SUPABASE_AUTH_URL")
    if not auth_url:
        # SUPABASE_PUBLIC_URL 形如 http://host:port/supabase（env.example.txt:36），
        # 经 nginx 映射到 auth:9999 与 rest:3000。
        public = os.environ.get("SUPABASE_PUBLIC_URL", "").rstrip("/")
        auth_url = f"{public}/auth/v1" if public else DEFAULT_AUTH_URL
    return rest_url.rstrip("/"), auth_url.rstrip("/")


def _service_headers(service_key: str) -> Dict[str, str]:
    return {
        "apikey": service_key,
        "Authorization": f"Bearer {service_key}",
    }


def _lookup_tenant(client: httpx.Client, rest_url: str, tenant_code: str) -> Dict[str, Any]:
    response = client.get(
        f"{rest_url}/tenants",
        params={"select": "id,name,is_active", "code": f"eq.{tenant_code}"},
    )
    if response.status_code != 200:
        _die(
            EXIT_REMOTE,
            f"查询租户失败（{tenant_code}）：HTTP {response.status_code} {response.text[:200]}",
        )
    rows = response.json()
    if not rows:
        _die(EXIT_CONFIG, f"租户不存在：{tenant_code}（tenants.code）")
    if len(rows) > 1:
        _die(EXIT_CONFIG, f"租户代码不唯一：{tenant_code} 返回 {len(rows)} 行")
    row = rows[0]
    if row.get("is_active") is False:
        _die(EXIT_CONFIG, f"租户已停用（is_active=false）：{tenant_code}")
    return row


def _create_auth_user(
    client: httpx.Client,
    auth_url: str,
    email: str,
    password: str,
    tenant_id: str,
    display_name: str,
) -> Dict[str, Any]:
    # 租户只进 app_metadata。自助注册写不了 app_metadata；迁移 049 的触发器
    # 也不再读取客户端可写的 user_metadata.tenant_id。随后仍用 service role
    # 写 profiles.tenant_id，因此旧触发器和新触发器下管理员建用户都能归租户。
    payload = {
        "email": email,
        "password": password,
        "email_confirm": True,
        "user_metadata": {
            "display_name": display_name,
        },
        "app_metadata": {
            "tenant_id": tenant_id,
        },
    }
    response = client.post(f"{auth_url}/admin/users", json=payload)
    if response.status_code not in (200, 201):
        _die(
            EXIT_REMOTE,
            f"GoTrue Admin API 创建用户失败：HTTP {response.status_code} {response.text[:300]}",
        )
    return response.json()


def _patch_profile(
    client: httpx.Client,
    rest_url: str,
    user_id: str,
    fields: Dict[str, Any],
    expect: Dict[str, Any],
) -> None:
    """service role 写 profiles，并断言返回行里的字段已经是目标值。"""
    for _attempt in range(3):
        response = client.patch(
            f"{rest_url}/profiles",
            params={"id": f"eq.{user_id}"},
            headers={"Prefer": "return=representation"},
            json=fields,
        )
        if response.status_code != 200:
            _die(
                EXIT_REMOTE,
                f"更新 profiles 失败：HTTP {response.status_code} {response.text[:200]}",
            )
        rows = response.json()
        if len(rows) == 1 and all(rows[0].get(key) == value for key, value in expect.items()):
            return
        if len(rows) == 0:
            time.sleep(1.0)
            continue
        _die(
            EXIT_CONFIG,
            f"profiles 更新影响 {len(rows)} 行（期望 1 行且字段匹配），user_id={user_id}",
        )
    _die(
        EXIT_CONFIG,
        f"未找到 profiles 行（user_id={user_id}）；handle_new_user 触发器可能未执行，"
        "请检查迁移 001 与 049 后重试（用户已创建，勿重复执行本命令）",
    )


def _set_profile_role(
    client: httpx.Client,
    rest_url: str,
    user_id: str,
    role: str,
) -> None:
    if role == "user":
        return
    _patch_profile(client, rest_url, user_id, {"role": role}, {"role": role})


def _set_profile_tenant(
    client: httpx.Client,
    rest_url: str,
    user_id: str,
    tenant_id: str,
) -> None:
    _patch_profile(
        client, rest_url, user_id, {"tenant_id": tenant_id}, {"tenant_id": tenant_id}
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="通过 GoTrue Admin API 创建用户（租户服务端注入；ADR-0020）",
    )
    parser.add_argument("--email", required=True, help="登录邮箱（同时默认显示名）")
    parser.add_argument("--tenant-code", required=True, help="租户代码（tenants.code；服务端解析为 UUID 注入）")
    parser.add_argument(
        "--role",
        choices=list(ALLOWED_ROLES),
        default="user",
        help="角色：super_admin / tenant_admin / user（恒为这三种，ADR-0020）",
    )
    parser.add_argument("--password", help="登录密码；缺省生成随机密码并只打印一次")
    parser.add_argument("--display-name", help="显示名；缺省用邮箱地址")
    parser.add_argument("--rest-url", help="PostgREST 根地址（默认 SUPABASE_URL 或 localhost:3002）")
    parser.add_argument("--auth-url", help="GoTrue 根地址（默认 SUPABASE_AUTH_URL / SUPABASE_PUBLIC_URL/auth/v1 或 localhost:9999）")
    parser.add_argument("--timeout", type=float, default=15.0, help="单请求超时秒数")
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="允许把 service-role 发到非本机的 http 地址。默认拒绝",
    )
    args = parser.parse_args()

    email = args.email.strip()
    if not email or "@" not in email:
        _die(EXIT_CONFIG, f"邮箱无效：{email!r}")

    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not service_key:
        _die(EXIT_CONFIG, "环境变量 SUPABASE_SERVICE_ROLE_KEY 未设置（与 API 容器同源）")

    rest_url, auth_url = _resolve_urls(args)
    _require_secure_transport(rest_url, allow_insecure=args.allow_insecure_http)
    _require_secure_transport(auth_url, allow_insecure=args.allow_insecure_http)
    password = args.password or secrets.token_urlsafe(12)
    display_name = (args.display_name or email).strip()

    with httpx.Client(
        headers=_service_headers(service_key),
        timeout=args.timeout,
    ) as client:
        tenant = _lookup_tenant(client, rest_url, args.tenant_code)
        created = _create_auth_user(
            client, auth_url, email, password, str(tenant["id"]), display_name
        )
        user_id = created.get("id")
        if not user_id:
            _die(EXIT_REMOTE, f"GoTrue 响应缺少用户 id：{json.dumps(created)[:200]}")
        _set_profile_tenant(client, rest_url, user_id, str(tenant["id"]))
        _set_profile_role(client, rest_url, user_id, args.role)

    print("用户已创建（ADR-0020 身份 owner 契约：角色恒为三种，租户服务端注入）")
    print(f"  email        : {email}")
    print(f"  user_id      : {user_id}")
    print(f"  tenant       : {args.tenant_code} ({tenant.get('name')})")
    print(f"  role         : {args.role}")
    if not args.password:
        print(f"  password     : {password}   # 仅此一次显示，请立即转交用户")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
