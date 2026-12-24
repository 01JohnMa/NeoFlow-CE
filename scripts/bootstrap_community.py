#!/usr/bin/env python3
"""Community 首跑引导：用内置种子创建并发布含 root_instruction 的抽取配置。

按 2026-10-29 评审 B3 / 裁决 (f)：ADR-0015 的 root_instruction 回填由运维者
「重新发布」完成，而非数据迁移（039_seed_root_instruction.sql 已按评审删除）。
本脚本只服务全新安装：在数据库迁移之后、scripts/create_user.py 之前运行。

发布语义与 services/configuration_service.py 的 publish_configuration 一致，
以等价 SQL 经 PostgREST（service_role，与 scripts/create_user.py 同一凭据）执行：

  1. 种子定义先过 validate_extract_definition（与
     scripts/seed_extract_configuration.py 相同的作者契约）；
  2. 已发布配置先回到 draft（既有「更新草稿会把 published 打回 draft」的语义），
     再由草稿生成新的不可变 Revision（021 触发器禁止 UPDATE，只增不改）；
  3. 发布时把 root_instruction 烘焙为 data_schema.description（ADR-0015 单一
     写入源，configuration_service 的 publish 同款），终态断言
     Revision.data_schema.description == root_instruction。

仅服务全新安装：目标配置已达终态 → no-op 退出；需要改动但检测到已有用户
（public.profiles 非空；PostgREST 面不暴露 auth schema）→ 拒绝执行，防止
误用于未完成 ADR-0015 回填的公司谱系库（评审 B3 状态 B/C：草稿/当前
Revision 会被种子文本覆盖）。

用法（默认面向 supabase/docker-compose.yml 的宿主机端口 rest:3002）：

    SUPABASE_SERVICE_ROLE_KEY=<service-role-key> \\
        python3 scripts/bootstrap_community.py --rest-url http://localhost:3002

经统一入口（nginx /supabase/*）时：--rest-url http://<host>:<port>/supabase/rest/v1
（也可用环境变量 SUPABASE_URL 指定 rest 根地址）。

幂等：终态（当前 Revision 已含 root_instruction 且 description 与之一致）重复
运行为 no-op，不追加 Revision。若中途失败停在 draft，修复后重跑本脚本即可。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from services.extract_configuration import validate_extract_definition  # noqa: E402

SEED = ROOT / "configurations/seeds/invoice-basic-info.json"
# 039 在空库上保证的默认租户 UUID。公司租户改名迁移不进入社区导出。
DEFAULT_TENANT_ID = "a0000000-0000-0000-0000-000000000001"
CONFIG_CODE = "INVOICE_BASIC_INFO"

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_REMOTE = 2


class ConfigError(Exception):
    """状态不符合预期；脚本拒绝改动。"""


class RemoteError(Exception):
    """PostgREST 请求失败。"""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError("PostgREST 发生重定向；请直接指定最终 REST 地址")


class Rest:
    """最小 PostgREST 客户端（stdlib only，凭据走 service_role key）。"""

    def __init__(self, base_url: str, service_key: str, timeout: float = 30.0) -> None:
        self.base = base_url.rstrip("/")
        self.service_key = service_key
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, str]] = None,
        body: Any = None,
        prefer: Optional[str] = None,
    ) -> Any:
        from urllib.parse import urlencode

        url = self.base + path
        if params:
            url += "?" + urlencode(params)
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {
            "apikey": self.service_key,
            "Authorization": f"Bearer {self.service_key}",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        if prefer:
            headers["Prefer"] = prefer
        req = Request(url, data=data, method=method, headers=headers)
        try:
            with build_opener(NoRedirect).open(req, timeout=self.timeout) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except HTTPError as exc:
            detail = exc.read()[:300].decode("utf-8", "replace")
            raise RemoteError(f"{method} {path} HTTP {exc.code}: {detail}") from exc


def load_seed() -> Dict[str, Any]:
    """读取种子并按发布语义构造两个版本的定义。"""
    payload = json.loads(SEED.read_text(encoding="utf-8"))
    draft = validate_extract_definition(payload["definition"])
    root_instruction = draft.get("root_instruction")
    if not isinstance(root_instruction, str) or not root_instruction.strip():
        raise ConfigError("种子缺少 root_instruction（ADR-0015：发布时强制非空）")
    published = deepcopy(draft)
    published.setdefault("extraction_strategy", "full_document")
    published["data_schema"]["description"] = root_instruction
    return {"payload": payload, "draft": draft, "published": published}


def find_configuration(rest: Rest) -> Optional[Dict[str, Any]]:
    rows = rest.request(
        "GET",
        "/configurations",
        params={
            "select": "id,status,current_revision_id,project_id",
            "code": f"eq.{CONFIG_CODE}",
            "tenant_id": f"eq.{DEFAULT_TENANT_ID}",
            "type": "eq.extract",
        },
    )
    if not isinstance(rows, list):
        raise RemoteError("GET /configurations 返回格式异常")
    if len(rows) > 1:
        raise ConfigError("发现多个相同 code 的配置；拒绝自动选择或覆盖")
    return rows[0] if rows else None


def has_end_users(rest: Rest) -> bool:
    """全新安装判定：首跑引导先于 create_user.py，此刻应没有任何用户。

    PostgREST 面不暴露 auth schema（supabase/docker-compose.yml 的
    PGRST_DB_SCHEMAS=public,storage,graphql_public），因此以 public.profiles
    代替：每个 auth 用户由 handle_new_user 触发器写入一行
    （supabase/migrations/001_multi_tenant.sql）。
    """
    try:
        rows = rest.request("GET", "/profiles", params={"select": "id", "limit": "1"})
    except RemoteError as exc:
        raise ConfigError(
            f"无法核对 profiles（{exc}）；拒绝在未确认全新安装的库上改动"
        ) from exc
    return bool(rows)


def current_revision(rest: Rest, revision_id: str) -> Dict[str, Any]:
    rows = rest.request(
        "GET",
        "/configuration_revisions",
        params={"select": "id,definition", "id": f"eq.{revision_id}"},
    )
    if not isinstance(rows, list) or len(rows) != 1:
        raise ConfigError(f"当前 Revision 不存在或返回多行：{revision_id}")
    return rows[0]


def is_single_author_end_state(config: Dict[str, Any], revision: Dict[str, Any]) -> bool:
    """ADR-0015 终态：已发布，且当前 Revision 的 description 由 root_instruction 烘焙。"""
    definition = revision.get("definition") or {}
    root = definition.get("root_instruction")
    description = (definition.get("data_schema") or {}).get("description")
    return (
        config.get("status") == "published"
        and isinstance(root, str)
        and bool(root.strip())
        and description == root
    )


def pick_default_project(rest: Rest) -> str:
    rows = rest.request(
        "GET",
        "/projects",
        params={
            "select": "id",
            "tenant_id": f"eq.{DEFAULT_TENANT_ID}",
            "is_default": "eq.true",
        },
    )
    if not isinstance(rows, list) or not rows:
        raise ConfigError(
            "默认租户没有默认项目；请确认迁移（含 039_ensure_default_tenant.sql）已应用"
        )
    if len(rows) > 1:
        raise ConfigError("默认租户存在多个默认项目；拒绝自动选择")
    return str(rows[0]["id"])


def create_draft(rest: Rest, seed: Dict[str, Any], project_id: str) -> str:
    payload = seed["payload"]
    rows = rest.request(
        "POST",
        "/configurations",
        body={
            "tenant_id": DEFAULT_TENANT_ID,
            "project_id": project_id,
            "name": payload["name"],
            "code": payload["code"],
            "description": payload["description"],
            "type": "extract",
            "status": "draft",
            "draft_definition": seed["draft"],
        },
        prefer="return=representation",
    )
    if not isinstance(rows, list) or len(rows) != 1 or rows[0].get("status") != "draft":
        raise RemoteError("创建草稿配置的响应异常；请按 code 检查现状后重跑")
    return str(rows[0]["id"])


def _expect_one_row(rows: Any, action: str) -> Dict[str, Any]:
    if not isinstance(rows, list) or len(rows) != 1:
        raise RemoteError(f"{action} 影响行数异常（期望 1 行）：{rows!r}")
    return rows[0]


def publish(rest: Rest, configuration_id: str, seed: Dict[str, Any]) -> Dict[str, Any]:
    """等价 SQL 复刻 configuration_service 的 更新草稿 → 发布 序列。"""
    _expect_one_row(
        rest.request(
            "PATCH",
            "/configurations",
            params={"id": f"eq.{configuration_id}"},
            body={"draft_definition": seed["draft"], "status": "draft"},
            prefer="return=representation",
        ),
        "更新草稿",
    )
    rows = rest.request(
        "GET",
        "/configuration_revisions",
        params={
            "select": "revision_number",
            "configuration_id": f"eq.{configuration_id}",
            "order": "revision_number.desc",
            "limit": "1",
        },
    )
    last = rows[0]["revision_number"] if isinstance(rows, list) and rows else 0
    revision = _expect_one_row(
        rest.request(
            "POST",
            "/configuration_revisions",
            body={
                "configuration_id": configuration_id,
                "revision_number": int(last) + 1,
                "definition": seed["published"],
                "published_at": datetime.now(timezone.utc).isoformat(),
            },
            prefer="return=representation",
        ),
        "写入 Revision",
    )
    revision_id = revision.get("id")
    if not revision_id:
        raise RemoteError("Revision 响应缺少 id")
    _expect_one_row(
        rest.request(
            "PATCH",
            "/configurations",
            params={"id": f"eq.{configuration_id}"},
            body={"status": "published", "current_revision_id": revision_id},
            prefer="return=representation",
        ),
        "切换 current_revision_id",
    )
    return {"revision_id": str(revision_id), "revision_number": int(last) + 1}


def verify_end_state(rest: Rest, configuration_id: str, revision_id: str, seed: Dict[str, Any]) -> None:
    config = _expect_one_row(
        rest.request(
            "GET",
            "/configurations",
            params={"select": "id,status,current_revision_id,draft_definition", "id": f"eq.{configuration_id}"},
        ),
        "读取配置终态",
    )
    if config.get("status") != "published" or config.get("current_revision_id") != revision_id:
        raise RemoteError("配置终态异常：status/current_revision_id 与刚发布的 Revision 不一致")
    revision = current_revision(rest, revision_id)
    definition = revision["definition"]
    root = definition.get("root_instruction")
    description = (definition.get("data_schema") or {}).get("description")
    expected_root = seed["published"]["root_instruction"]
    if root != expected_root or description != expected_root:
        raise RemoteError(
            "Revision 终态违反单一作者约定：data_schema.description 与 root_instruction 不一致"
        )
    draft_root = (config.get("draft_definition") or {}).get("root_instruction")
    if draft_root != expected_root:
        raise RemoteError("draft_definition 缺少 root_instruction（下次发布会退回旧口径）")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Community 首跑引导：创建并发布含 root_instruction 的种子抽取配置（仅全新安装）",
    )
    parser.add_argument(
        "--rest-url",
        help="PostgREST 根地址（默认 SUPABASE_URL 或 http://localhost:3002）",
    )
    args = parser.parse_args()

    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not service_key:
        print("错误: 环境变量 SUPABASE_SERVICE_ROLE_KEY 未设置（与 API 容器同源）", file=sys.stderr)
        return EXIT_CONFIG
    rest_url = (args.rest_url or os.environ.get("SUPABASE_URL") or "http://localhost:3002").strip()
    parsed = urlparse(rest_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname \
            or parsed.username or parsed.password or parsed.query or parsed.fragment:
        print(f"错误: rest-url 必须是合法 HTTP(S) URL：{rest_url!r}", file=sys.stderr)
        return EXIT_CONFIG
    if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        print("错误: 远程 REST 必须使用 HTTPS，避免明文发送 service-role 凭据", file=sys.stderr)
        return EXIT_CONFIG

    try:
        seed = load_seed()
        rest = Rest(rest_url, service_key)
        config = find_configuration(rest)
        if config is not None and config.get("current_revision_id"):
            revision = current_revision(rest, str(config["current_revision_id"]))
            if is_single_author_end_state(config, revision):
                print(json.dumps({
                    "action": "unchanged",
                    "configuration_id": config["id"],
                    "revision_id": revision["id"],
                }, ensure_ascii=False))
                return EXIT_OK
        if has_end_users(rest):
            print(
                "错误: 仅服务全新安装——检测到已有用户（profiles 非空）且目标配置未达终态；"
                "公司谱系库请按 ADR-0015 由运维者重新发布，勿用本脚本",
                file=sys.stderr,
            )
            return EXIT_CONFIG
        if config is None:
            configuration_id = create_draft(rest, seed, pick_default_project(rest))
            action = "created"
        else:
            configuration_id = str(config["id"])
            action = "republished"
        outcome = publish(rest, configuration_id, seed)
        verify_end_state(rest, configuration_id, outcome["revision_id"], seed)
        print(json.dumps({
            "action": action,
            "configuration_id": configuration_id,
            "revision_id": outcome["revision_id"],
            "revision_number": outcome["revision_number"],
        }, ensure_ascii=False))
        return EXIT_OK
    except ConfigError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except RemoteError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return EXIT_REMOTE
    except (ValueError, OSError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return EXIT_CONFIG


if __name__ == "__main__":
    raise SystemExit(main())
