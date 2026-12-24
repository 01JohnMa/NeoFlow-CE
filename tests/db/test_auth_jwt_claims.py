"""在已迁移的库上执行 tests/db/test_auth_jwt_claims.sql。"""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests.db.require_database import require_database

SQL = Path(__file__).with_name("test_auth_jwt_claims.sql")


def test_auth_jwt_claims_sql() -> None:
    url = require_database()
    result = subprocess.run(
        ["psql", url, "-v", "ON_ERROR_STOP=1", "-f", str(SQL)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
