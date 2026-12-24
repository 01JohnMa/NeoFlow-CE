-- 并发受理结束后的落库状态：每个场景的结果表与 processing_jobs / idempotency_records 对得上。
-- psql -v scenarios=R1,R2,R3,R5 -v per_scenario=6 -f 本文件
--
-- psql 不在 $$...$$ 里面做变量替换，所以先用会话设置把参数带进去。

SET gate.scenarios TO :'scenarios';
SET gate.per_scenario TO :'per_scenario';

DO $$
DECLARE
    v_scenarios text[] := string_to_array(current_setting('gate.scenarios'), ',');
    v_per int := current_setting('gate.per_scenario')::int;
    v_tenant uuid := (SELECT id FROM tenants WHERE code = 'extract-admission-race');
    v_scenario text;
    v_count int;
    v_ok int;
    v_reused int;
    v_distinct_jobs int;
    v_jobs int;
    v_job uuid;
    v_reason_counts text;
    v_resource text;
BEGIN
    FOREACH v_scenario IN ARRAY v_scenarios LOOP
        SELECT count(*),
               count(*) FILTER (WHERE status = 'ok'),
               count(*) FILTER (WHERE status = 'reused'),
               count(DISTINCT job_id),
               (array_agg(job_id) FILTER (WHERE status = 'ok'))[1]
          INTO v_count, v_ok, v_reused, v_distinct_jobs, v_job
          FROM _gate_extract_admission_results
         WHERE scenario = v_scenario;
        IF v_count <> v_per THEN
            RAISE EXCEPTION '%：应有 % 个受理结果，实际 %（有竞争会话没跑完）', v_scenario, v_per, v_count;
        END IF;

        SELECT count(*) INTO v_jobs FROM processing_jobs j
         WHERE j.tenant_id = v_tenant
           AND j.document_ids && ARRAY(SELECT doc_id FROM _gate_extract_admission_docs WHERE scenario = v_scenario);

        -- 每个场景里各状态 / 原因的个数，报错时一并带出来
        SELECT string_agg(status || '/' || coalesce(reason, '-'), ', ' ORDER BY idx) INTO v_reason_counts
          FROM _gate_extract_admission_results WHERE scenario = v_scenario;

        IF v_scenario IN ('R1', 'R2', 'R3') THEN
            -- 并发提交只建出一个 Job：ok 恰好一次，落库 Job 恰好一个
            IF v_ok <> 1 OR v_distinct_jobs <> 1 OR v_jobs <> 1 THEN
                RAISE EXCEPTION '%：并发提交只应建出一个 Job —— ok=%，结果里不同的 Job=%，落库 Job=%（%）',
                    v_scenario, v_ok, v_distinct_jobs, v_jobs, v_reason_counts;
            END IF;
        END IF;

        -- 谁先拿到锁不确定：每次恰好一个 ok，其余都算落选
        IF v_scenario = 'R1' THEN
            -- 落选的全部被在途冲突挡下，且不带 Job
            IF EXISTS (
                SELECT 1 FROM _gate_extract_admission_results
                 WHERE scenario = 'R1' AND status <> 'ok' AND NOT (
                     status = 'conflict' AND reason = 'document_in_active_job'
                     AND job_id IS NULL AND document_id IS NULL)
            ) THEN
                RAISE EXCEPTION 'R1：落选的提交应全部是 conflict/document_in_active_job（%）', v_reason_counts;
            END IF;
            -- 落选的文档上没有 Job
            IF EXISTS (
                SELECT 1 FROM processing_jobs j
                 WHERE j.tenant_id = v_tenant
                   AND j.document_ids && ARRAY(
                       SELECT doc_id FROM _gate_extract_admission_docs d
                        WHERE d.scenario = 'R1'
                          AND d.doc_id NOT IN (
                              SELECT document_id FROM _gate_extract_admission_results
                               WHERE scenario = 'R1' AND status = 'ok'))
            ) THEN
                RAISE EXCEPTION 'R1：落选的文档上建出了 Job';
            END IF;
        END IF;

        IF v_scenario = 'R2' THEN
            IF EXISTS (
                SELECT 1 FROM _gate_extract_admission_results
                 WHERE scenario = 'R2' AND status <> 'ok' AND NOT (
                     status = 'reused' AND reason = 'idempotent_replay' AND job_id = v_job)
            ) THEN
                RAISE EXCEPTION 'R2：其余提交应全部重放同一个 Job %（%）', v_job, v_reason_counts;
            END IF;
            -- 键只占一条记录，指向那个 Job
            SELECT resource_id INTO v_resource FROM idempotency_records
             WHERE owner = 'extract-admission-race:owner' AND operation = 'extract-jobs' AND idempotency_key = 'K';
            IF v_resource IS DISTINCT FROM v_job::text THEN
                RAISE EXCEPTION 'R2：幂等记录应指向 Job %，实际 %', v_job, coalesce(v_resource, '<missing>');
            END IF;
        END IF;

        IF v_scenario = 'R3' THEN
            IF EXISTS (
                SELECT 1 FROM _gate_extract_admission_results
                 WHERE scenario = 'R3' AND status <> 'ok' AND NOT (
                     status = 'conflict' AND reason = 'idempotency_key_reused_with_different_request'
                     AND job_id IS NULL AND document_id IS NULL)
            ) THEN
                RAISE EXCEPTION 'R3：换了指纹的提交应全部被拒，且不带回 Job（%）', v_reason_counts;
            END IF;
        END IF;

        IF v_scenario = 'R5' THEN
            -- 对照：互不相干的提交全部受理，各建一个 Job
            IF v_ok <> v_per OR v_jobs <> v_per THEN
                RAISE EXCEPTION 'R5：内容各不相同的提交应全部 ok —— ok=% / %，落库 Job=%（%）',
                    v_ok, v_per, v_jobs, v_reason_counts;
            END IF;
        END IF;

        RAISE NOTICE 'RACE %：ok=% reused=% Job=%（%）', v_scenario, v_ok, v_reused, v_jobs, v_reason_counts;
    END LOOP;

    RAISE NOTICE 'EXTRACT ADMISSION RACE OK: %，每场景 % 个并发提交', current_setting('gate.scenarios'), v_per;
END $$;
