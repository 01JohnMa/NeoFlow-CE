"""已记录迁移的校验和变了，默认必须失败。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from tests.db.require_database import require_database

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "supabase" / "migrations" / "run_migrations.sh"


def _env(url: str, migrations: Path, allow: str) -> dict[str, str]:
    parsed = urlparse(url)
    env = os.environ.copy()
    env.update(
        {
            "DB_HOST": parsed.hostname or "127.0.0.1",
            "DB_PORT": str(parsed.port or 5432),
            "DB_NAME": parsed.path.lstrip("/") or "postgres",
            "DB_USER": parsed.username or "postgres",
            "DB_PASSWORD": parsed.password or "",
            "MIGRATIONS_DIR": str(migrations),
            "MIGRATION_ALLOW_CHECKSUM_MISMATCH": allow,
        }
    )
    return env


def test_checksum_mismatch_fails_unless_overridden(tmp_path: Path) -> None:
    url = require_database()
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "053_audit_profile_tenant_bindings.sql").write_text(
        "-- tampered\nSELECT 1;\n",
        encoding="utf-8",
    )
    blocked = subprocess.run(
        ["sh", str(SCRIPT)],
        env=_env(url, migrations, ""),
        capture_output=True,
        text=True,
    )
    assert blocked.returncode != 0
    assert "不一致" in blocked.stdout + blocked.stderr
    allowed = subprocess.run(
        ["sh", str(SCRIPT)],
        env=_env(url, migrations, "1"),
        capture_output=True,
        text=True,
    )
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr
