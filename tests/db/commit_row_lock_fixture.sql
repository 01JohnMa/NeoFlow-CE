-- 两会话争用同一 Job 行的前置数据。输出每行：<用例> <job_id>；租户按 code = 'commit-row-lock' 查找。
-- 用例名临时记在 processing_jobs.error 上，只为下面这条 SELECT 输出 job_id；
-- 成功交卷会清掉 error，所以争用结束后的核对按这里输出的 job_id 找 Job。
-- psql -v cases=expire,commit -t -A -f 本文件
-- 每个用例一个已认领、已绑定解析结果的 Extract Job，截止时间在一小时之后。
-- 预算与绑定直接写库而不走 RPC：本用例考的是行锁与交卷函数，不走 RPC 才不会留下删不掉的质量快照。
--
-- psql 不在 $$...$$ 里面做变量替换，所以先用会话设置把参数带进去，DO 块里再用 current_setting 读。

SET gate.cases TO :'cases';

INSERT INTO tenants (name, code) VALUES ('commit-row-lock', 'commit-row-lock');
INSERT INTO documents (file_name, file_path, tenant_id)
SELECT 'source.pdf', '/tmp/commit-row-lock/source.pdf', id FROM tenants WHERE code = 'commit-row-lock';

DO $$
DECLARE
    v_case text;
    v_job uuid;
    v_parse uuid;
    v_tenant uuid;
    v_doc uuid;
BEGIN
    FOREACH v_case IN ARRAY string_to_array(current_setting('gate.cases'), ',') LOOP
        INSERT INTO processing_jobs (
            job_id, status, stage, tenant_id, document_ids, locked_by, locked_at, attempts,
            execution_budget, error
        )
        SELECT gen_random_uuid(), 'processing', 'llm', t.id, ARRAY[d.id], 'holder', NOW(), 1,
               jsonb_build_object('max_requests', 5, 'requests_used', 0,
                                  'deadline', (NOW() + INTERVAL '1 hour')::text),
               v_case
          FROM tenants t JOIN documents d ON d.tenant_id = t.id
         WHERE t.code = 'commit-row-lock'
        RETURNING job_id, tenant_id, document_ids[1] INTO v_job, v_tenant, v_doc;

        INSERT INTO results (tenant_id, job_id, document_id, sample_key, data, engine)
        VALUES (v_tenant, v_job, v_doc, 'parse', '{"markdown":"source","pages":[]}'::jsonb,
                '{"name":"mineru"}'::jsonb)
        RETURNING id INTO v_parse;
        UPDATE processing_jobs SET parse_result_id = v_parse WHERE job_id = v_job;
    END LOOP;
END $$;

SELECT error, job_id
  FROM processing_jobs
 WHERE error = ANY (string_to_array(:'cases', ','))
   AND tenant_id = (SELECT id FROM tenants WHERE code = 'commit-row-lock')
 ORDER BY error;
