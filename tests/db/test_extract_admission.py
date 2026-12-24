"""Extract 事务受理（迁移 060）的数据库用例，在已迁移的库上执行 tests/db 的 SQL。

- test_extract_admission.sql：文档权限、同内容在途冲突、幂等重放 / 冲突 / 占位绑定 / 保留期、
  活动 Job 上限、整笔回滚、执行权限。单会话，逐步断言。
- verify_extract_admission_race.sh：N 个会话同时提交同一份内容，只建出一个 Job；
  同键同指纹返回同一 Job，不同指纹被拒。多会话，持锁放行，不靠 sleep 对时。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from tests.db.require_database import require_database

DB_DIR = Path(__file__).resolve().parent


def _psql(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["psql", url, "-X", "-q", "-v", "ON_ERROR_STOP=1", *args],
        capture_output=True,
        text=True,
        timeout=180,
    )


def _connection_env(url: str) -> dict[str, str]:
    parsed = urlparse(url)
    env = os.environ.copy()
    env.update(
        {
            "DB_HOST": parsed.hostname or "127.0.0.1",
            "DB_PORT": str(parsed.port or 5432),
            "DB_NAME": parsed.path.lstrip("/") or "postgres",
            "DB_USER": parsed.username or "postgres",
            "DB_PASSWORD": parsed.password or "",
        }
    )
    return env


def test_extract_admission_sql() -> None:
    url = require_database()
    cleanup = DB_DIR / "extract_admission_cleanup.sql"
    before = _psql(url, "-f", str(cleanup))
    assert before.returncode == 0, before.stderr
    try:
        result = _psql(url, "-f", str(DB_DIR / "test_extract_admission.sql"))
    finally:
        _psql(url, "-f", str(cleanup))
    assert result.returncode == 0, result.stderr


def test_concurrent_identical_submissions_admit_one_job() -> None:
    url = require_database()
    result = subprocess.run(
        ["sh", str(DB_DIR / "verify_extract_admission_race.sh")],
        env=_connection_env(url),
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXTRACT ADMISSION RACE OK" in result.stderr, result.stdout + result.stderr
