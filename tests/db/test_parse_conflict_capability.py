"""Parse 受理的活动冲突只在 parse 请求行之间比较（迁移 059），在已迁移的库上执行 tests/db 的 SQL。

- test_parse_conflict_capability.sql：放宽 capability CHECK 之后，extract 请求行既不制造冲突也不被复用
- test_parse_admission_equivalence.sql：只有 parse 请求行时，受理结果与 057 的定义逐步一致
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests.db.require_database import require_database

ROOT = Path(__file__).resolve().parents[2]
DB_DIR = Path(__file__).resolve().parent
PREVIOUS_MIGRATION = ROOT / "supabase" / "migrations" / "057_idempotency_records_and_retention.sql"


def _psql(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["psql", url, "-X", "-q", "-v", "ON_ERROR_STOP=1", *args],
        capture_output=True,
        text=True,
        timeout=180,
    )


def test_parse_conflict_scan_reads_parse_request_rows_only() -> None:
    url = require_database()
    result = _psql(url, "-f", str(DB_DIR / "test_parse_conflict_capability.sql"))
    assert result.returncode == 0, result.stderr


def test_parse_admission_matches_the_057_definition(tmp_path: Path) -> None:
    url = require_database()
    extracted = subprocess.run(
        [
            "sh",
            str(DB_DIR / "previous_function.sh"),
            str(PREVIOUS_MIGRATION),
            "admit_parse_request",
            "admit_parse_request_previous",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert extracted.returncode == 0, extracted.stderr
    previous = tmp_path / "admit_parse_request_previous.sql"
    previous.write_text(extracted.stdout, encoding="utf-8")
    result = _psql(
        url,
        "-v",
        f"previous={previous}",
        "-f",
        str(DB_DIR / "test_parse_admission_equivalence.sql"),
    )
    assert result.returncode == 0, result.stderr


def test_previous_function_helper_reports_a_missing_definition() -> None:
    """取不到上一版定义时必须报错，不能让等价性用例空跑。"""
    result = subprocess.run(
        [
            "sh",
            str(DB_DIR / "previous_function.sh"),
            str(PREVIOUS_MIGRATION),
            "no_such_function",
            "x",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert "no_such_function" in result.stderr
