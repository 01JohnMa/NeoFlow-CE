#!/usr/bin/env python3
"""给自建部署生成 .env 里的密钥（只用 Python 标准库）。

生成五个值：SECRET_KEY、POSTGRES_PASSWORD、JWT_SECRET，以及用 JWT_SECRET
按 HS256 签出的 ANON_KEY（role=anon）与 SERVICE_ROLE_KEY（role=service_role）。
GoTrue、PostgREST 和 API 都用同一个 JWT_SECRET 验签，所以这两个 key 必须由它签出。

用法：
  python3 scripts/generate_env_secrets.py                 # 打印到终端，自己粘进 .env
  python3 scripts/generate_env_secrets.py --env-file .env # 直接写入 .env

写入 .env 时只填还是占位符（<...>）或为空的键，已有的真实值不动，也不在终端打印密钥。
JWT_SECRET 已有真实值时，ANON_KEY / SERVICE_ROLE_KEY 用它来签；
JWT_SECRET 还是占位符而两个 key 已经填过，会拒绝改动（新密钥会让旧 key 全部失效）。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path

KEYS = ("SECRET_KEY", "POSTGRES_PASSWORD", "JWT_SECRET", "ANON_KEY", "SERVICE_ROLE_KEY")
SIGNED = {"ANON_KEY": "anon", "SERVICE_ROLE_KEY": "service_role"}
TEN_YEARS = 10 * 365 * 24 * 3600


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def sign_role_key(jwt_secret: str, role: str, *, now: int | None = None) -> str:
    """签一个 Supabase 自建用的长期 role key（HS256）。"""
    issued = int(time.time()) if now is None else now
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64url(
        json.dumps(
            {"role": role, "iss": "supabase", "iat": issued, "exp": issued + TEN_YEARS},
            separators=(",", ":"),
        ).encode()
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    signature = hmac.new(jwt_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64url(signature)}"


def is_unset(value: str | None) -> bool:
    if value is None:
        return True
    text = value.strip()
    return text == "" or (text.startswith("<") and text.endswith(">"))


def generate(existing: dict[str, str] | None = None) -> dict[str, str]:
    """返回需要填的键与值。existing 里已有真实值的键不出现在结果里。"""
    current = dict(existing or {})
    jwt_secret = current.get("JWT_SECRET")
    jwt_unset = is_unset(jwt_secret)
    signed_already = [k for k in SIGNED if not is_unset(current.get(k))]
    if jwt_unset and signed_already:
        raise SystemExit(
            "JWT_SECRET 还是占位符，但 "
            + "、".join(signed_already)
            + " 已经有值。新的 JWT_SECRET 会让它们失效，拒绝改动；"
            "请先清空这两个 key 或填回原来的 JWT_SECRET。"
        )
    out: dict[str, str] = {}
    if is_unset(current.get("SECRET_KEY")):
        out["SECRET_KEY"] = secrets.token_urlsafe(32)
    if is_unset(current.get("POSTGRES_PASSWORD")):
        # 只用字母数字，避免出现在连接串里需要转义
        out["POSTGRES_PASSWORD"] = secrets.token_hex(16)
    if jwt_unset:
        jwt_secret = secrets.token_urlsafe(48)
        out["JWT_SECRET"] = jwt_secret
    assert jwt_secret is not None
    for key, role in SIGNED.items():
        if is_unset(current.get(key)):
            out[key] = sign_role_key(jwt_secret, role)
    return out


def read_env(path: Path) -> tuple[list[str], dict[str, str]]:
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    values: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip()
    return lines, values


def write_env(path: Path, lines: list[str], updates: dict[str, str]) -> list[str]:
    done: list[str] = []
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        key = stripped.split("=", 1)[0].strip() if "=" in stripped else ""
        if key in updates and not stripped.startswith("#") and key not in done:
            newline = "\n" if line.endswith("\n") else ""
            out.append(f"{key}={updates[key]}{newline}")
            done.append(key)
        else:
            out.append(line)
    for key in KEYS:
        if key in updates and key not in done:
            if out and not out[-1].endswith("\n"):
                out[-1] += "\n"
            out.append(f"{key}={updates[key]}\n")
            done.append(key)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".env.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("".join(out))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成自建部署 .env 里的密钥")
    parser.add_argument(
        "--env-file",
        help="直接写入这个 .env（只填占位符或空值，不打印密钥）",
    )
    args = parser.parse_args(argv)
    if args.env_file:
        path = Path(args.env_file)
        if not path.is_file():
            print(f"找不到 {path}，先执行 cp env.example.txt .env", file=sys.stderr)
            return 1
        lines, values = read_env(path)
        updates = generate(values)
        if not updates:
            print(f"{path} 里的密钥都已填写，没有改动")
            return 0
        filled = write_env(path, lines, updates)
        print(f"已写入 {path}：" + "、".join(filled))
        return 0
    for key, value in generate().items():
        print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
