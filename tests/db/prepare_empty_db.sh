#!/bin/sh
# 在空库上应用社区迁移链，供 JWT / 身份 SQL 回归使用。
# 不启动 GoTrue：000 之后补一张最小 auth.users，让 003 和 031 能继续。
# 公司种子迁移即使文件还在仓库里也会跳过。
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
DB_HOST="${DB_HOST:-127.0.0.1}"
DB_PORT="${DB_PORT:-5432}"
DB_NAME="${DB_NAME:-postgres}"
DB_USER="${DB_USER:-postgres}"
DB_PASSWORD="${DB_PASSWORD:-}"
MIGRATIONS_DIR="${MIGRATIONS_DIR:-$ROOT/supabase/migrations}"
# 社区导出里没有公司种子迁移。主干上若这些文件还在，调用方自己设置
# MIGRATION_SKIP_FILES，不要把公司租户代码写进这个脚本。
MIGRATION_SKIP_FILES="${MIGRATION_SKIP_FILES:-}"

export PGPASSWORD="$DB_PASSWORD"
psql_db() {
  psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME" -v ON_ERROR_STOP=1 "$@"
}

psql_db -f "$MIGRATIONS_DIR/000_init.sql" >/dev/null
psql_db <<'SQL' >/dev/null
CREATE TABLE IF NOT EXISTS auth.users (
    instance_id uuid DEFAULT '00000000-0000-0000-0000-000000000000',
    id uuid PRIMARY KEY,
    email varchar,
    raw_app_meta_data jsonb,
    raw_user_meta_data jsonb,
    is_sso_user boolean NOT NULL DEFAULT false
);
SQL

SHA=$(sha256sum "$MIGRATIONS_DIR/000_init.sql" | awk '{print $1}')
psql_db <<SQL >/dev/null
CREATE TABLE IF NOT EXISTS public.schema_migrations (
    filename text PRIMARY KEY,
    checksum text,
    applied_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO public.schema_migrations (filename, checksum)
VALUES ('000_init.sql', '${SHA}')
ON CONFLICT (filename) DO NOTHING;
SQL

DB_HOST="$DB_HOST" DB_PORT="$DB_PORT" DB_NAME="$DB_NAME" DB_USER="$DB_USER" \
DB_PASSWORD="$DB_PASSWORD" MIGRATIONS_DIR="$MIGRATIONS_DIR" \
MIGRATION_SKIP_FILES="$MIGRATION_SKIP_FILES" \
sh "$MIGRATIONS_DIR/run_migrations.sh"
