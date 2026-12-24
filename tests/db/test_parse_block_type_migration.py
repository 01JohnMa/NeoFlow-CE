"""056：清除带旧块类型名的已存解析数据（幂等；有未结束任务或质量评估引用时整体拒绝）。"""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests.db.require_database import require_database

ROOT = Path(__file__).resolve().parents[2]
SQL = Path(__file__).with_name("test_parse_block_type_migration.sql")
FIXTURE = Path(__file__).with_name("test_parse_block_type_migration_fixture.sql")
MIGRATION = ROOT / "supabase" / "migrations" / "056_parse_block_provider_type_names.sql"


def _psql(url: str, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["psql", url, "-v", "ON_ERROR_STOP=1", "-v", f"migration={MIGRATION}", "-v", f"fixture={FIXTURE}", *args],
        input=stdin,
        capture_output=True,
        text=True,
    )


def test_parse_block_type_migration_sql() -> None:
    url = require_database()
    result = _psql(url, "-f", str(SQL))
    assert result.returncode == 0, result.stderr


def test_migration_refuses_while_an_affected_job_is_unfinished() -> None:
    url = require_database()
    script = """
BEGIN;
\\i :fixture
UPDATE processing_jobs SET status = 'processing' WHERE job_id = (SELECT id FROM _fx WHERE name = 'jA');
\\i :migration
ROLLBACK;
"""
    result = _psql(url, "-f", "-", stdin=script)
    assert result.returncode != 0
    assert "056: 1 个任务仍在进行" in result.stderr, result.stderr


def test_migration_refuses_when_a_quality_report_or_dataset_references_a_removed_snapshot() -> None:
    url = require_database()
    dataset = """
BEGIN;
\\i :fixture
INSERT INTO field_quality_datasets (tenant_id, kind, field_path, cases)
VALUES ((SELECT id FROM _fx WHERE name = 'tenant'), 'synthetic', 'a.b',
        jsonb_build_array(jsonb_build_object('extract_job_id', (SELECT id FROM _fx WHERE name = 'jA')::text)));
\\i :migration
ROLLBACK;
"""
    result = _psql(url, "-f", "-", stdin=dataset)
    assert result.returncode != 0
    assert "条质量报告或数据集引用了将被清除的快照" in result.stderr, result.stderr

    # 引用的是不会被清除的任务（jB 是原名数据）：不拦。
    harmless = dataset.replace("WHERE name = 'jA'", "WHERE name = 'jB'")
    result = _psql(url, "-f", "-", stdin=harmless)
    assert result.returncode == 0, result.stderr
