-- 持锁会话（后台运行）：先占住租户受理锁，等 N 个竞争会话全部阻塞在受理函数里之后才放锁。
-- 竞争会话是 extract_admission_race_contender.sql。
-- psql -v waiters=<N> -f 本文件
--
-- 1. 锁租户行（与 admit_extract_request / delete_document_guarded 同一把锁）；
-- 2. 登记信号：本事务持有一把用例专用的 advisory lock，竞争会话看它出现才发起受理；
-- 3. 等 pg_locks 里正好有 N 把没拿到的锁指向本事务或租户行：先到的那个会话在等本事务
--    （transactionid），其余的在排它后面的队（同一行的 tuple lock）；
-- 4. 提交放锁，N 个竞争会话这才依次进入受理函数。
-- 不靠 sleep 对时：放锁的前提是 N 个会话确实已经卡在锁上。
-- 这里只看 pg_locks，不看 pg_stat_activity：后者的内容在一个事务里首次读取之后就不再更新。

SET gate.waiters TO :'waiters';

BEGIN;

DO $$
DECLARE
    v_waiters int := current_setting('gate.waiters')::int;
    v_blocked int := 0;
    v_spins int := 0;
BEGIN
    PERFORM 1 FROM tenants WHERE code = 'extract-admission-race' FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION '持锁会话：找不到租户 extract-admission-race（先跑 extract_admission_race_fixture.sql）';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('extract-admission-race', 0));

    LOOP
        v_blocked := (
            SELECT count(*) FROM pg_locks
             WHERE NOT granted
               AND ((locktype = 'transactionid' AND transactionid::text = pg_current_xact_id()::text)
                 OR (locktype = 'tuple' AND relation = 'tenants'::regclass))
        );
        EXIT WHEN v_blocked >= v_waiters;
        PERFORM pg_sleep(0.01);
        v_spins := v_spins + 1;
        IF v_spins > 2000 THEN
            RAISE EXCEPTION '持锁会话：20 秒内只等到 % / % 个会话阻塞在受理锁上', v_blocked, v_waiters;
        END IF;
    END LOOP;
END $$;

COMMIT;
