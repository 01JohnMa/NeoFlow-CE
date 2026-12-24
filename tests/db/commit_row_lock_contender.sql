-- 竞争会话（前台运行）。持锁会话是 commit_row_lock_holder.sql。
-- psql -v job_id=<uuid> -v expect_status=<status> -v contender_data=<json> -v engine=<json> -f 本文件
--
-- 等到持锁信号（按 Job 派生的 advisory lock 已被占用）之后才发起成功交卷，于是交卷函数
-- 阻塞在 Job 行锁上；持锁会话收尾并提交之后，函数才拿到锁、读到 Job 的最新状态。
-- 拿到锁之后的交卷结果必须是 expect_status。
--
-- psql 不在 $$...$$ 里面做变量替换，所以先用会话设置把参数带进去。

SET gate.job_id TO :'job_id';
SET gate.expect_status TO :'expect_status';
SET gate.contender_data TO :'contender_data';
SET gate.engine TO :'engine';

DO $$
DECLARE
    v_job uuid := current_setting('gate.job_id');
    v_key bigint := hashtextextended('commit-row-lock:' || v_job::text, 0);
    v_spins int := 0;
    v_started timestamptz;
    v_status text;
    v_reason text;
BEGIN
    LOOP
        IF pg_try_advisory_lock(v_key) THEN
            PERFORM pg_advisory_unlock(v_key);
            PERFORM pg_sleep(0.01);
            v_spins := v_spins + 1;
            IF v_spins > 1000 THEN
                RAISE EXCEPTION '竞争会话：10 秒内没等到 Job % 的持锁信号', v_job;
            END IF;
        ELSE
            EXIT;
        END IF;
    END LOOP;

    v_started := clock_timestamp();
    -- 用 Job 自己的认领令牌交卷：这是持有租约的 worker 在截止之前发起、却被行锁挡住的那次交卷。
    SELECT out_status, out_reason INTO v_status, v_reason
      FROM commit_extract_job(v_job, 'holder', 1, 'ok', NULL,
                              current_setting('gate.contender_data')::jsonb,
                              current_setting('gate.engine')::jsonb);
    IF v_status IS DISTINCT FROM current_setting('gate.expect_status') THEN
        RAISE EXCEPTION '竞争会话：等锁之后交卷应得 %，实际 %/%', current_setting('gate.expect_status'), v_status, v_reason;
    END IF;
    RAISE NOTICE 'CONTENDER OK: Job % 等锁 % 之后交卷 %/%', v_job, clock_timestamp() - v_started, v_status, v_reason;
END $$;
