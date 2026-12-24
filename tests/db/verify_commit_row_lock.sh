#!/bin/sh
# 两个会话争用同一 Job 行，验证交卷函数是"拿到行锁之后"才读 Job 状态与截止时间：
#   expire ：竞争会话在截止之前发起成功交卷，等锁期间截止时间过去 → expired/deadline_exceeded
#   commit ：竞争会话等的是一次已经生效的成功交卷，且自己的载荷不同 → already_committed，结果不被覆盖
# 持锁会话等到竞争会话真的阻塞在行锁上才收尾，两个会话的先后顺序是确定的，不靠 sleep 对时。
#
# 用法（连接参数同 tests/db/prepare_empty_db.sh）：
#   DB_HOST=... DB_PORT=... DB_NAME=... DB_USER=... [DB_PASSWORD=...] \
#   [COMMIT_ROW_LOCK_CASES=expire,commit] sh tests/db/verify_commit_row_lock.sh
#
# 库里必须有完整的迁移链（交卷函数栈含 045、047、058）。
# commit 用例会留下一份删不掉的抽取质量快照，只能对一次性数据库运行；
# 要保持干净的库只跑 COMMIT_ROW_LOCK_CASES=expire。
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
SQL_DIR="$ROOT/tests/db"
DB_HOST="${DB_HOST:-127.0.0.1}"
DB_PORT="${DB_PORT:-5432}"
DB_NAME="${DB_NAME:-postgres}"
DB_USER="${DB_USER:-postgres}"
DB_PASSWORD="${DB_PASSWORD:-}"
CASES="${COMMIT_ROW_LOCK_CASES:-expire,commit}"
FIXTURE="${TMPDIR:-/tmp}/commit-row-lock-fixture.$$"

ENGINE='{"name":"test-engine"}'
HOLDER_DATA='{"from":"holder"}'
CONTENDER_DATA='{"from":"contender"}'

export PGPASSWORD="$DB_PASSWORD"
psql_db() {
    psql -X -q -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME" -v ON_ERROR_STOP=1 "$@"
}

HOLDER=""
cleanup() {
    if [ -n "$HOLDER" ]; then
        kill "$HOLDER" 2>/dev/null || true
    fi
    rm -f "$FIXTURE"
    if ! psql_db -f "$SQL_DIR/commit_row_lock_cleanup.sql" >/dev/null 2>&1; then
        echo "commit-row-lock：清理测试数据失败，租户 commit-row-lock 的行可能留在库里" >&2
    fi
}
trap cleanup EXIT INT TERM

# 上一次异常退出留下的行先清掉；用例按租户 code 定位。
psql_db -f "$SQL_DIR/commit_row_lock_cleanup.sql"

psql_db -v cases="$CASES" -t -A -F' ' -f "$SQL_DIR/commit_row_lock_fixture.sql" > "$FIXTURE"

JOB_IDS=""
for CASE in $(printf '%s' "$CASES" | tr ',' ' '); do
    JOB=$(awk -v c="$CASE" '$1 == c {print $2}' "$FIXTURE")
    if [ -z "$JOB" ]; then
        echo "commit-row-lock：用例 $CASE 没有前置 Job" >&2
        exit 1
    fi
    JOB_IDS="$JOB_IDS${JOB_IDS:+,}$JOB"
    case "$CASE" in
        expire) EXPIRE=yes; COMMITS=no;  EXPECT=expired ;;
        commit) EXPIRE=no;  COMMITS=yes; EXPECT=already_committed ;;
        *) echo "commit-row-lock：未知用例 $CASE" >&2; exit 1 ;;
    esac

    # 持锁会话在后台等竞争会话上锁；竞争会话在前台等到持锁信号后交卷。
    psql_db -v job_id="$JOB" -v expire_deadline="$EXPIRE" -v holder_commits="$COMMITS" \
            -v holder_data="$HOLDER_DATA" -v engine="$ENGINE" \
            -f "$SQL_DIR/commit_row_lock_holder.sql" >/dev/null &
    HOLDER=$!
    psql_db -v job_id="$JOB" -v expect_status="$EXPECT" -v contender_data="$CONTENDER_DATA" \
            -v engine="$ENGINE" \
            -f "$SQL_DIR/commit_row_lock_contender.sql"
    wait "$HOLDER"
    HOLDER=""
done

# 成功交卷会清掉 Job 上的用例标记，所以核对时按 fixture 输出的 job_id 找 Job。
psql_db -v cases="$CASES" -v job_ids="$JOB_IDS" -v holder_data="$HOLDER_DATA" \
        -v contender_data="$CONTENDER_DATA" -v engine="$ENGINE" \
        -f "$SQL_DIR/commit_row_lock_verify.sql"
