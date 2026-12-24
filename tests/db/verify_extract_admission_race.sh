#!/bin/sh
# N 个会话同时提交同一份内容，验证 Extract 受理在一个事务里完成（迁移 060）：
#   R1 同一份内容、不带幂等键   → 恰好一次 ok，其余 conflict/document_in_active_job，只建出一个 Job
#   R2 同一份内容、同键同指纹   → 恰好一次 ok，其余 reused 并指向同一个 Job
#   R3 同一个幂等键、不同指纹   → 恰好一次 ok，其余 conflict/idempotency_key_reused_with_different_request
#   R5 内容各不相同、不带幂等键 → 全部 ok（对照：受理锁不误拒互不相干的提交）
#
# 每个场景：持锁会话先占住租户受理锁，等 N 个竞争会话全部阻塞在受理函数里才放锁（不靠 sleep 对时），
# 所以 N 次提交确实在同时争用。场景的含义、核对项分别写在 contender / verify 两个 SQL 的开头。
#
# 用法（连接参数同 tests/db/prepare_empty_db.sh）：
#   DB_HOST=... DB_PORT=... DB_NAME=... DB_USER=... [DB_PASSWORD=...] \
#   [EXTRACT_ADMISSION_RACERS=6] sh tests/db/verify_extract_admission_race.sh
# 库里必须有迁移 060。用例数据按租户 code 定位，脚本结束时清理，可以重复执行。
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
SQL_DIR="$ROOT/tests/db"
DB_HOST="${DB_HOST:-127.0.0.1}"
DB_PORT="${DB_PORT:-5432}"
DB_NAME="${DB_NAME:-postgres}"
DB_USER="${DB_USER:-postgres}"
DB_PASSWORD="${DB_PASSWORD:-}"
RACERS="${EXTRACT_ADMISSION_RACERS:-6}"
SCENARIOS="R1,R2,R3,R5"
HOLDER_LOG="${TMPDIR:-/tmp}/extract-admission-race-holder.$$.log"

export PGPASSWORD="$DB_PASSWORD"
psql_db() {
    psql -X -q -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME" -v ON_ERROR_STOP=1 "$@"
}

CONTENDERS=""
HOLDER=""
cleanup() {
    for pid in $CONTENDERS $HOLDER; do
        kill "$pid" 2>/dev/null || true
    done
    rm -f "$HOLDER_LOG"
    if ! psql_db -f "$SQL_DIR/extract_admission_cleanup.sql" >/dev/null 2>&1; then
        echo "extract-admission-race：清理测试数据失败，租户 extract-admission-race 的行可能留在库里" >&2
    fi
}
trap cleanup EXIT INT TERM

# 上一次异常退出留下的行先清掉
psql_db -f "$SQL_DIR/extract_admission_cleanup.sql"
psql_db -v scenarios="$SCENARIOS" -v per_scenario="$RACERS" \
    -f "$SQL_DIR/extract_admission_race_fixture.sql" >/dev/null

for SCENARIO in $(printf '%s' "$SCENARIOS" | tr ',' ' '); do
    # 持锁会话在后台等 N 个竞争会话上锁；竞争会话等到持锁信号后才发起受理。
    psql_db -v waiters="$RACERS" -f "$SQL_DIR/extract_admission_race_holder.sql" >"$HOLDER_LOG" 2>&1 &
    HOLDER=$!
    CONTENDERS=""
    IDX=1
    while [ "$IDX" -le "$RACERS" ]; do
        psql_db -v scenario="$SCENARIO" -v idx="$IDX" \
            -f "$SQL_DIR/extract_admission_race_contender.sql" >/dev/null &
        CONTENDERS="$CONTENDERS $!"
        IDX=$((IDX + 1))
    done

    STATUS=0
    for pid in $CONTENDERS; do
        wait "$pid" || STATUS=1
    done
    CONTENDERS=""
    if [ "$STATUS" -ne 0 ]; then
        cat "$HOLDER_LOG" >&2
        echo "extract-admission-race：场景 $SCENARIO 有竞争会话失败" >&2
        exit 1
    fi
    wait "$HOLDER" || {
        cat "$HOLDER_LOG" >&2
        HOLDER=""
        echo "extract-admission-race：场景 $SCENARIO 的持锁会话失败" >&2
        exit 1
    }
    HOLDER=""
done

psql_db -v scenarios="$SCENARIOS" -v per_scenario="$RACERS" -f "$SQL_DIR/extract_admission_race_verify.sql"
