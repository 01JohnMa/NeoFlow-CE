-- 持锁会话（后台运行）。竞争会话是 commit_row_lock_contender.sql。
-- psql -v job_id=<uuid> -v expire_deadline=yes|no -v holder_commits=yes|no \
--      -v holder_data=<json> -v engine=<json> -f 本文件
--
-- 1. 锁住 Job 行；
-- 2. 登记"已持锁"信号：本事务持有一把按 Job 派生的 advisory lock，竞争会话看到它才发起交卷，
--    所以竞争会话的交卷一定发起在持锁之后、截止时间之前；
-- 3. 等竞争会话真的阻塞在本行的锁上（它在等本事务的 transactionid）；
-- 4. 收尾并提交，竞争会话这才拿到行锁：
--      expire_deadline=yes：先把截止时间改到过去 —— 竞争会话在等锁期间越过了截止时间
--      holder_commits=yes ：先以同一个认领令牌完成一次成功交卷（载荷不同）——
--                          竞争会话等的是一次已经生效的交卷，像是响应丢失后的重发
--
-- psql 不在 $$...$$ 里面做变量替换，所以先用会话设置把 job_id 带进去。

SET gate.job_id TO :'job_id';

BEGIN;

DO $$
DECLARE
    v_job uuid := current_setting('gate.job_id');
    v_spins int := 0;
BEGIN
    PERFORM 1 FROM processing_jobs WHERE job_id = v_job FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION '持锁会话：找不到 Job %', v_job;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('commit-row-lock:' || v_job::text, 0));

    LOOP
        EXIT WHEN EXISTS (
            SELECT 1 FROM pg_locks
             WHERE locktype = 'transactionid' AND NOT granted
               AND transactionid::text = pg_current_xact_id()::text
        );
        PERFORM pg_sleep(0.01);
        v_spins := v_spins + 1;
        IF v_spins > 1000 THEN
            RAISE EXCEPTION '持锁会话：10 秒内没有会话阻塞在 Job % 的行锁上', v_job;
        END IF;
    END LOOP;
END $$;

UPDATE processing_jobs
   SET execution_budget = jsonb_set(execution_budget, '{deadline}',
                                    to_jsonb((NOW() - INTERVAL '1 second')::text))
 WHERE job_id = current_setting('gate.job_id')::uuid AND :'expire_deadline' = 'yes';

SELECT out_status, out_reason
  FROM commit_extract_job(current_setting('gate.job_id')::uuid, 'holder', 1, 'ok', NULL,
                          :'holder_data'::jsonb, :'engine'::jsonb)
 WHERE :'holder_commits' = 'yes';

COMMIT;
