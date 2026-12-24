"""045 + 047 + 058 的 Extract 交卷契约，在已迁移的库上执行 tests/db 的 SQL。

- test_extract_commit_deadline.sql：过期截止、失效租约、重复交卷、响应丢失回读、质量快照（整段事务回滚）
- verify_commit_row_lock.sh 的 expire 用例：交卷在拿到 Job 行锁之后才检查截止时间。
  两个会话争用同一行，用的是提交过的测试数据，脚本结束时清理；只跑不留下不可删除快照的 expire 用例。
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
            "COMMIT_ROW_LOCK_CASES": "expire",
        }
    )
    return env


def test_extract_commit_deadline_sql() -> None:
    url = require_database()
    result = _psql(url, "-f", str(DB_DIR / "test_extract_commit_deadline.sql"))
    assert result.returncode == 0, result.stderr


def test_commit_waiting_for_the_row_lock_rechecks_the_deadline() -> None:
    url = require_database()
    result = subprocess.run(
        ["sh", str(DB_DIR / "verify_commit_row_lock.sh")],
        env=_connection_env(url),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
