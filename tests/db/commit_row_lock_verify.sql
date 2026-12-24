-- 两会话争用结束后的落库状态。两个会话各自报过返回值，这里核对它们合起来留下了什么。
-- psql -v cases=expire,commit -v job_ids=<与 cases 一一对应的 uuid，逗号分隔> \
--      -v holder_data=<json> -v contender_data=<json> -v engine=<json> -v ON_ERROR_STOP=1 -f 本文件
--
-- psql 不在 $$...$$ 里面做变量替换，所以先用会话设置把参数带进去。

SET gate.cases TO :'cases';
SET gate.job_ids TO :'job_ids';
SET gate.holder_data TO :'holder_data';

DO $$
DECLARE
    v_cases text[] := string_to_array(current_setting('gate.cases'), ',');
    v_jobs uuid[] := string_to_array(current_setting('gate.job_ids'), ',')::uuid[];
    v_tenant uuid := (SELECT id FROM tenants WHERE code = 'commit-row-lock');
    v_case text;
    v_job uuid;
    v_status text;
    v_count int;
    v_data jsonb;
BEGIN
    IF v_tenant IS NULL OR cardinality(v_cases) <> cardinality(v_jobs) THEN
        RAISE EXCEPTION '用例与 Job 没有对上：cases=% job_ids=%', v_cases, v_jobs;
    END IF;

    FOR i IN 1 .. cardinality(v_cases) LOOP
        v_case := v_cases[i];
        v_job := v_jobs[i];
        SELECT status INTO v_status FROM processing_jobs WHERE job_id = v_job AND tenant_id = v_tenant;
        IF v_status IS NULL THEN
            RAISE EXCEPTION '%：找不到用例的 Job %', v_case, v_job;
        END IF;

        IF v_case = 'expire' THEN
            -- 竞争会话在截止之前发起交卷、在截止之后才拿到锁：被拒，什么都不写。
            SELECT count(*) INTO v_count FROM results WHERE job_id = v_job AND sample_key = 'extract';
            IF v_status <> 'processing' OR v_count <> 0 THEN
                RAISE EXCEPTION 'expire：等锁期间越过截止的交卷落了库（status=% extract 结果=% 行）', v_status, v_count;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM processing_jobs
                 WHERE job_id = v_job AND usage IS NULL
                   AND (execution_budget->>'deadline')::timestamptz <= NOW()) THEN
                RAISE EXCEPTION 'expire：用例没有做到"截止之后才拿到锁"，或被拒的交卷写了用量';
            END IF;
        ELSIF v_case = 'commit' THEN
            -- 竞争会话等的是一次已经生效的交卷：结果只有先落库的那一份，后来的载荷没有覆盖它。
            SELECT count(*), (array_agg(data))[1] INTO v_count, v_data
              FROM results WHERE job_id = v_job AND sample_key = 'extract';
            IF v_status <> 'completed' OR v_count <> 1
               OR v_data <> current_setting('gate.holder_data')::jsonb THEN
                RAISE EXCEPTION 'commit：等锁后的重复交卷改写了结果（status=% extract 结果=% 行 data=%）', v_status, v_count, v_data;
            END IF;
            SELECT count(*) INTO v_count FROM quality_extract_artifacts WHERE job_id = v_job;
            IF v_count <> 1 THEN
                RAISE EXCEPTION 'commit：成功交卷的质量快照应恰好一份，实际 % 份', v_count;
            END IF;
        ELSE
            RAISE EXCEPTION '未知的用例：%', v_case;
        END IF;
    END LOOP;

    RAISE NOTICE 'COMMIT ROW LOCK OK: %', current_setting('gate.cases');
END $$;
