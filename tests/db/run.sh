#!/bin/sh
# 隔离数据库门禁（PR2b）：在临时 PostgreSQL 15 实例上验证迁移与并发不变量。
# 用法：
#   sh tests/db/run.sh
# 可选环境变量：
#   NF_DB_GATE_DIR   临时目录的父目录（默认 $TMPDIR 或 /tmp；每次运行在里面新建自己的子目录）
#   NF_DB_GATE_PORT  端口（默认 55433；实例只监听 Unix socket，端口只影响 socket 文件名）
# 说明：
# - 只依赖本机 PostgreSQL 15 工具（initdb / pg_ctl / psql / createdb），
#   兼容 Homebrew postgresql@15 与 Debian/Ubuntu 路径；
# - 使用 TMPDIR 下的独立数据目录与端口（默认 55433），退出时自动销毁；
#   多个会话同时跑互不影响；
# - 不连接任何现有数据库；不读取 .env。
#
# 门禁里有两个库，覆盖面不同：
#   nf_gate        最小前置 schema（bootstrap_min.sql）+ 挑出来的迁移。快，但函数栈不是生产的。
#                  045 / 047 不在这个库里跑，也不能拆开硬加：
#                  - 047 单独应用不会报错，但它调用的 commit_extract_job_before_quality 和
#                    质量快照表来自 045；缺了它们，每次交卷都报错（047 的函数体是 plpgsql，
#                    建函数时不解析表和函数名）。
#                  - 045 需要 041/042 的 field_learning_* 表；041 的外键指向 021 的
#                    configuration_revisions；021 又用到 000/001 的函数和旧模板表。
#                  在最小 schema 上补这些，等于再写一遍迁移链，还是容易走样的那一种。
#   nf_gate_chain  空库 + 完整迁移链（prepare_empty_db.sh，与 CI 的空库迁移同一条路）。
#                  交卷函数是生产的层次：commit_extract_job（058）→ commit_extract_job_before_usage
#                  （047）→ commit_extract_job_before_quality（045 / 030）。过期截止、失效租约、
#                  重复交卷、响应丢失回读、质量快照、两个会话争用同一 Job 行，都在这个库里验证。
#
# 接受的残差（2026-09）："交卷持锁期间被重新认领"的双会话用例仍不做——它验证的是
# claim_next_processing_job 的 SKIP LOCKED 与交卷行锁这两段 PostgreSQL 原生语义的衔接，
# 残余场景限于多副本 worker + 超长网络分区。worker 副本 >1 或租约阈值调低时升级为必测。
# 交卷对交卷的双会话争用不在此列，见 tests/db/verify_commit_row_lock.sh。

set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
GATE_DIR=$(mktemp -d "${NF_DB_GATE_DIR:-${TMPDIR:-/tmp}}/neoflow-db-gate.XXXXXX")
PORT="${NF_DB_GATE_PORT:-55433}"
DB_NAME="nf_gate"
CHAIN_DB_NAME="nf_gate_chain"

find_pg_bin() {
    if command -v initdb >/dev/null 2>&1; then
        dirname "$(command -v initdb)"
        return
    fi
    for candidate in \
        /opt/homebrew/opt/postgresql@15/bin \
        /usr/lib/postgresql/15/bin \
        /usr/local/opt/postgresql@15/bin; do
        if [ -x "$candidate/initdb" ]; then
            echo "$candidate"
            return
        fi
    done
    echo ""
}

PG_BIN=$(find_pg_bin)
if [ -z "$PG_BIN" ]; then
    echo "未找到 PostgreSQL 15 工具（initdb/pg_ctl/psql）；请先安装 postgresql@15" >&2
    exit 1
fi
export PATH="$PG_BIN:$PATH"

cleanup() {
    if [ -d "$GATE_DIR/data" ]; then
        pg_ctl -D "$GATE_DIR/data" -m immediate stop >/dev/null 2>&1 || true
    fi
    rm -rf "$GATE_DIR"
}
trap cleanup EXIT INT TERM

echo "[gate] 初始化临时实例: $GATE_DIR (port $PORT)"
initdb -D "$GATE_DIR/data" -U postgres --auth=trust --locale=C >/dev/null
pg_ctl -D "$GATE_DIR/data" \
    -o "-p $PORT -k $GATE_DIR -c listen_addresses=" \
    -l "$GATE_DIR/pg.log" start >/dev/null
createdb -h "$GATE_DIR" -p "$PORT" -U postgres "$DB_NAME"

psql_gate() {
    psql -h "$GATE_DIR" -p "$PORT" -U postgres -d "$DB_NAME" -v ON_ERROR_STOP=1 -q "$@"
}
psql_chain() {
    psql -X -h "$GATE_DIR" -p "$PORT" -U postgres -d "$CHAIN_DB_NAME" -v ON_ERROR_STOP=1 -q "$@"
}

# 完整迁移链在空库上跑不通公司种子迁移：它们依赖公司数据或 GoTrue 的真实 auth.users。
# 名单取自社区导出的排除清单；社区导出树里这些文件本来就不在，这里是空操作。
chain_skip_files() {
    exclude="$ROOT/editions/community/exclude.txt"
    [ -f "$exclude" ] || return 0
    grep -E '^supabase/migrations/[^/[:space:]]+\.sql([[:space:]]|$)' "$exclude" \
        | sed -E 's#^supabase/migrations/([^/[:space:]]+\.sql).*#\1#' \
        | paste -sd, -
}

# ---------------------------------------------------------------- 最小 schema 库
# 这一段的 commit_extract_job 是 030 的定义外加 058 的用量包装，没有 045 的质量快照，
# 也没有 047 的截止检查。只把它当作受理、认领、预算与幂等的回归看。

echo "[gate] 应用最小前置 schema"
psql_gate -f "$ROOT/tests/db/bootstrap_min.sql" >/dev/null

echo "[gate] 应用迁移 024"
psql_gate -f "$ROOT/supabase/migrations/024_parse_requests_and_admission.sql" >/dev/null

echo "[gate] 应用 Extract 迁移 026-028, 030"
psql_gate -f "$ROOT/supabase/migrations/026_extract_execution.sql" >/dev/null
psql_gate -f "$ROOT/supabase/migrations/027_extract_commit_hardening.sql" >/dev/null
psql_gate -f "$ROOT/supabase/migrations/028_extract_engine_required.sql" >/dev/null
psql_gate -f "$ROOT/supabase/migrations/030_extract_parse_job_binding.sql" >/dev/null

echo "[gate] 受理/交卷/删除冒烟"
psql_gate -f "$ROOT/tests/db/test_parse_admission.sql"

echo "[gate] 应用平台 Invocation 迁移 034"
psql_gate -f "$ROOT/supabase/migrations/034_processing_job_platform_invocation.sql" >/dev/null

echo "[gate] 过期幂等键保留请求台账"
psql_gate -f "$ROOT/supabase/migrations/057_idempotency_records_and_retention.sql" >/dev/null
psql_gate -f "$ROOT/tests/db/test_idempotency_retention.sql"

echo "[gate] Job token usage migration"
psql_gate -f "$ROOT/supabase/migrations/058_processing_job_usage.sql" >/dev/null
psql_gate -f "$ROOT/tests/db/test_token_usage.sql"

echo "[gate] 应用 059（活动冲突只在 parse 请求行之间比较），既有受理回归在新定义上重跑"
psql_gate -f "$ROOT/supabase/migrations/059_parse_conflict_capability_scope.sql" >/dev/null
psql_gate -f "$ROOT/tests/db/test_idempotency_retention.sql"

echo "[gate] Extract 预算/交卷契约冒烟（030 函数栈；045/047 只在下面的迁移链库里跑）"
psql_gate -f "$ROOT/tests/db/test_extract_commit.sql"

echo "[gate] 并发认领不变量"
psql_gate -f "$ROOT/tests/db/setup_claim_jobs.sql"
psql_gate -c "DO \$\$ BEGIN FOR i IN 1..40 LOOP PERFORM 1 FROM claim_next_processing_job('gate-worker-a', 1800); END LOOP; END \$\$;" &
CLAIM_A=$!
psql_gate -c "DO \$\$ BEGIN FOR i IN 1..40 LOOP PERFORM 1 FROM claim_next_processing_job('gate-worker-b', 1800); END LOOP; END \$\$;" &
CLAIM_B=$!
wait "$CLAIM_A"
wait "$CLAIM_B"
psql_gate -f "$ROOT/tests/db/verify_claim_concurrency.sql"

# ---------------------------------------------------------------- 迁移链库
echo "[gate] 迁移链库：空库应用完整迁移链（含 045 / 047 / 058 的真实交卷函数栈）"
createdb -h "$GATE_DIR" -p "$PORT" -U postgres "$CHAIN_DB_NAME"
if ! DB_HOST="$GATE_DIR" DB_PORT="$PORT" DB_NAME="$CHAIN_DB_NAME" DB_USER=postgres DB_PASSWORD="" \
        MIGRATION_SKIP_FILES="$(chain_skip_files)" \
        sh "$ROOT/tests/db/prepare_empty_db.sh" > "$GATE_DIR/chain.log" 2>&1; then
    echo "[gate] 迁移链库建立失败。$(psql --version)。日志：" >&2
    cat "$GATE_DIR/chain.log" >&2
    exit 1
fi

echo "[gate] 迁移链库：对外角色能执行的函数只有白名单"
psql_chain -f "$ROOT/tests/db/test_function_privileges.sql"

echo "[gate] 迁移链库：交卷契约（过期截止、失效租约、重复交卷、响应丢失回读、质量快照）"
psql_chain -f "$ROOT/tests/db/test_extract_commit_deadline.sql"

echo "[gate] 迁移链库：两个会话争用同一 Job 行（持锁等待期间越过截止、等锁后的重复交卷）"
DB_HOST="$GATE_DIR" DB_PORT="$PORT" DB_NAME="$CHAIN_DB_NAME" DB_USER=postgres DB_PASSWORD="" \
    sh "$ROOT/tests/db/verify_commit_row_lock.sh"

echo "[gate] 迁移链库：Parse 活动冲突只在 parse 请求行之间比较"
psql_chain -f "$ROOT/tests/db/test_parse_conflict_capability.sql"

echo "[gate] 迁移链库：删除文档"
psql_chain -f "$ROOT/tests/db/test_delete_document.sql"

echo "[gate] 迁移链库：Extract 事务受理与并发去重"
psql_chain -f "$ROOT/tests/db/test_extract_admission.sql"
DB_HOST="$GATE_DIR" DB_PORT="$PORT" DB_NAME="$CHAIN_DB_NAME" DB_USER=postgres DB_PASSWORD="" \
    sh "$ROOT/tests/db/verify_extract_admission_race.sh"

# 直接测试迁移链最终安装的函数，不能重放早期签名覆盖后续迁移。
echo "[gate] 迁移链库：Classify/Split 输入绑定与原子交卷"
psql_chain -f "$ROOT/tests/db/test_capability_commit.sql"

echo "[gate] 迁移链库：Classify/Split 受理、完整解析绑定与任务内解析"
psql_chain -f "$ROOT/tests/db/test_sorting_requests.sql"

echo "[gate] 迁移链库：Review 受理、按文档绑定解析、交卷、人工结论与删除文档"
psql_chain -f "$ROOT/tests/db/test_review_requests.sql"

echo "[gate] 迁移链库：Compare 受理、绑定与交卷"
psql_chain -f "$ROOT/tests/db/test_compare_requests.sql"

echo "[gate] 迁移链库：Extract Strategy Profile 一次初始化"
psql_chain -f "$ROOT/tests/db/test_strategy_profile.sql"

echo "[gate] 迁移链库：Parse 受理行为对照 057 的定义"
sh "$ROOT/tests/db/previous_function.sh" \
    "$ROOT/supabase/migrations/057_idempotency_records_and_retention.sql" \
    admit_parse_request admit_parse_request_previous > "$GATE_DIR/admit_parse_request_previous.sql"
psql_chain -v previous="$GATE_DIR/admit_parse_request_previous.sql" \
    -f "$ROOT/tests/db/test_parse_admission_equivalence.sql"

echo "[gate] DB GATE PASS"
