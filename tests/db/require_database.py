"""数据库回归的共同门。

没有 NEOFLOW_TEST_DATABASE_URL 时跳过，并写明原因。
社区 CI 设置 NEOFLOW_DB_TESTS_REQUIRED=1：这时缺库或缺少 psql 必须失败，不能跳过。
"""

from __future__ import annotations

import os
import shutil

import pytest


def require_database() -> str:
    url = os.environ.get("NEOFLOW_TEST_DATABASE_URL", "").strip()
    required = os.environ.get("NEOFLOW_DB_TESTS_REQUIRED") == "1"
    if url and shutil.which("psql"):
        return url
    message = (
        "需要 NEOFLOW_TEST_DATABASE_URL 指向已迁移的库，并且本机有 psql。"
        "社区 CI 会设置 NEOFLOW_DB_TESTS_REQUIRED=1，缺依赖时失败而不是跳过。"
    )
    if required:
        pytest.fail(message)
    pytest.skip(message)
