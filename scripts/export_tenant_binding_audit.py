#!/usr/bin/env python3
"""导出 tenant_binding_audit。只打印审计行，不打印 service-role。

本机地址可以用 http。其他主机必须 https，除非显式 --allow-insecure-http。

    SUPABASE_SERVICE_ROLE_KEY=... \\
        python3 scripts/export_tenant_binding_audit.py \\
        --rest-url http://127.0.0.1:8099/supabase/rest/v1

管理员确认某个账号后，用 service role 把 profiles.access_quarantined 改回 false，
并写入确认过的 tenant_id。确认之前该账号不能登录。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from urllib.parse import urlparse
from urllib.request import Request, urlopen


def _die(message: str) -> None:
    print(f"错误: {message}", file=sys.stderr)
    raise SystemExit(1)


def _require_secure_transport(url: str, *, allow_insecure: bool) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.username or parsed.password or not host:
        _die("rest-url 不能携带用户信息，并且必须有主机名")
    if parsed.scheme == "https":
        return
    if parsed.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}:
        return
    if allow_insecure and parsed.scheme == "http":
        return
    _die("非本机地址必须使用 https。仅在明确接受明文传输时加 --allow-insecure-http")


def fetch_audit(rest_url: str, service_key: str, timeout: float) -> list:
    request = Request(
        f"{rest_url.rstrip('/')}/tenant_binding_audit?select=id,user_id,profile_tenant_id,app_metadata_tenant_id,user_metadata_tenant_id,action,detail,noted_at&order=id.asc",
        headers={
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Accept": "application/json",
        },
    )
    with urlopen(request, timeout=timeout) as response:
        body = response.read().decode("utf-8")
    rows = json.loads(body)
    if not isinstance(rows, list):
        _die("审计接口没有返回数组")
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="导出租户绑定审计")
    parser.add_argument("--rest-url", default=os.environ.get("SUPABASE_URL", "http://127.0.0.1:8099/supabase/rest/v1"))
    parser.add_argument("--allow-insecure-http", action="store_true")
    parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args()
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not service_key:
        _die("环境变量 SUPABASE_SERVICE_ROLE_KEY 未设置")
    _require_secure_transport(args.rest_url, allow_insecure=args.allow_insecure_http)
    rows = fetch_audit(args.rest_url, service_key, args.timeout)
    json.dump(rows, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
