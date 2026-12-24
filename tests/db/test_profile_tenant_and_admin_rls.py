"""051-053：is_admin 策略、050 不覆盖租户、审计、角色升降。"""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests.db.require_database import require_database

SQL = Path(__file__).with_name("test_profile_tenant_and_admin_rls.sql")


def test_profile_tenant_and_admin_rls_sql() -> None:
    url = require_database()
    result = subprocess.run(
        ["psql", url, "-v", "ON_ERROR_STOP=1", "-f", str(SQL)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
