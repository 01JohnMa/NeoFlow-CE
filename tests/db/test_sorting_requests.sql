-- 064：Classify/Split 受理、只认完整解析的绑定、任务内解析、用量与抽取去重范围（迁移链库）。
BEGIN;

CREATE FUNCTION pg_temp.admit(
    p_capability text, p_tenant uuid, p_user uuid, p_admin boolean, p_document uuid,
    p_rules text, p_key text DEFAULT NULL, p_cap int DEFAULT 100
) RETURNS TABLE (status text, request_id uuid, job_id uuid, reason text) LANGUAGE sql AS $$
    SELECT * FROM admit_sorting_request(
        p_capability, p_tenant, p_user, p_admin, p_document,
        jsonb_build_object('capability', p_capability, 'spec_version', '1',
                           'effective_params', jsonb_build_object('rules', p_rules)),
        NULL, NULL, p_key, p_capability || ':' || p_rules || ':' || p_document, 'gate', p_cap, NULL);
$$;

DO $$
DECLARE
    v_tenant uuid;
    v_other uuid;
    v_user uuid := gen_random_uuid();
    v_admin uuid := gen_random_uuid();
    v_document uuid;
    v_partial_document uuid;
    v_first record;
    v_again record;
    v_count int;
    v_whole uuid;
    v_job uuid;
    v_job2 uuid;
    v_parse uuid;
    v_status text;
    v_reason text;
    v_id uuid;
    v_data jsonb;
    v_partial jsonb := '{"pages":[],"engine":{"coverage":{"status":"incomplete","reason":"page_ranges_requested","requested_page_numbers":[1]}}}';
    v_engine jsonb := '{"capability":"classify","usage":{"input_tokens":10,"output_tokens":5,"model_requests":2}}';
BEGIN
    INSERT INTO tenants (name, code) VALUES ('sorting-gate', 'sorting-gate') RETURNING id INTO v_tenant;
    INSERT INTO tenants (name, code) VALUES ('sorting-other', 'sorting-other') RETURNING id INTO v_other;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id, content_hash)
    VALUES ('a.pdf', '/tmp/a.pdf', v_tenant, v_user, 'sorting-hash-a') RETURNING id INTO v_document;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('b.pdf', '/tmp/b.pdf', v_tenant, v_user) RETURNING id INTO v_partial_document;

    -- ---------------------------------------------------------------- A 归属
    SELECT * INTO v_first FROM pg_temp.admit('classify', v_tenant, gen_random_uuid(), false, v_document, 'r');
    IF v_first.status <> 'not_found' THEN RAISE EXCEPTION 'A 别人的文档应 not_found，实际 %', v_first.status; END IF;
    SELECT * INTO v_first FROM pg_temp.admit('classify', v_other, v_user, true, v_document, 'r');
    IF v_first.status <> 'not_found' THEN RAISE EXCEPTION 'A 别的租户应 not_found，实际 %', v_first.status; END IF;
    SELECT * INTO v_first FROM admit_sorting_request(
        'split', v_tenant, v_user, false, v_document, '{"capability":"classify"}',
        NULL, NULL, NULL, 'f', 'gate', 100, NULL);
    IF v_first.out_status <> 'invalid' THEN RAISE EXCEPTION 'A 规格与能力不符应 invalid'; END IF;

    -- ---------------------------------------------------------------- B 幂等
    SELECT * INTO v_first FROM pg_temp.admit('classify', v_tenant, v_user, false, v_document, 'r', 'k1');
    IF v_first.status <> 'ok' OR v_first.job_id IS NULL THEN RAISE EXCEPTION 'B 受理应 ok，实际 %', v_first; END IF;
    IF NOT EXISTS (SELECT 1 FROM processing_jobs WHERE job_id = v_first.job_id
                   AND request_id = v_first.request_id AND document_ids = ARRAY[v_document]
                   AND execution_spec->>'capability' = 'classify'
                   AND execution_spec->>'document_id' = v_document::text) THEN
        RAISE EXCEPTION 'B Job 行没有按受理写入';
    END IF;
    SELECT * INTO v_again FROM pg_temp.admit('classify', v_tenant, v_user, false, v_document, 'r', 'k1');
    IF v_again.status <> 'reused' OR v_again.job_id <> v_first.job_id OR v_again.reason <> 'idempotent_replay' THEN
        RAISE EXCEPTION 'B 同键重放应拿回原任务，实际 %', v_again;
    END IF;
    SELECT * INTO v_again FROM pg_temp.admit('classify', v_tenant, v_user, false, v_document, 'other', 'k1');
    IF v_again.status <> 'conflict' THEN RAISE EXCEPTION 'B 同键不同请求应 conflict，实际 %', v_again; END IF;
    SELECT * INTO v_again FROM pg_temp.admit('split', v_tenant, v_user, false, v_document, 'r', 'k1');
    IF v_again.status <> 'ok' THEN RAISE EXCEPTION 'B 幂等键按能力区分，实际 %', v_again; END IF;

    -- ---------------------------------------------------------------- C 在途复用与并行规则
    SELECT * INTO v_again FROM pg_temp.admit('classify', v_tenant, v_user, false, v_document, 'r', 'k2');
    IF v_again.status <> 'reused' OR v_again.job_id <> v_first.job_id OR v_again.reason <> 'active_request_reused' THEN
        RAISE EXCEPTION 'C 完全相同的在途请求应复用，实际 %', v_again;
    END IF;
    SELECT * INTO v_again FROM pg_temp.admit('classify', v_tenant, v_user, false, v_document, 'r', 'k2');
    IF v_again.job_id <> v_first.job_id OR v_again.reason <> 'idempotent_replay' THEN
        RAISE EXCEPTION 'C 别名记录应解析到原任务，实际 %', v_again;
    END IF;
    SELECT * INTO v_again FROM pg_temp.admit('classify', v_tenant, v_user, false, v_document, 'another-rules');
    IF v_again.status <> 'ok' OR v_again.job_id = v_first.job_id THEN
        RAISE EXCEPTION 'C 同一文档的另一套规则是另一个任务，实际 %', v_again;
    END IF;
    SELECT * INTO v_again FROM pg_temp.admit('classify', v_tenant, v_admin, true, v_document, 'r');
    IF v_again.status <> 'ok' THEN RAISE EXCEPTION 'C 别人的在途任务不复用（管理员可提交），实际 %', v_again; END IF;

    -- ---------------------------------------------------------------- D 活动任务上限
    SELECT count(*) INTO v_count FROM processing_jobs WHERE tenant_id = v_tenant AND status IN ('queued', 'processing');
    SELECT * INTO v_again FROM pg_temp.admit('classify', v_tenant, v_user, false, v_document, 'capped', 'k3', v_count);
    IF v_again.status <> 'limit_exceeded'
       OR EXISTS (SELECT 1 FROM job_requests WHERE tenant_id = v_tenant AND idempotency_key = 'k3') THEN
        RAISE EXCEPTION 'D 超上限应拒绝且不留记录，实际 %', v_again;
    END IF;

    -- ---------------------------------------------------------------- H 分类在跑时照常受理抽取
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM admit_extract_request(v_tenant, v_user, false, v_document, '{"capability":"extract"}');
    IF v_status <> 'ok' THEN RAISE EXCEPTION 'H 分类在途不应挡住抽取，实际 %/%', v_status, v_reason; END IF;
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM admit_extract_request(v_tenant, v_user, false, v_document, '{"capability":"extract"}');
    IF v_status <> 'conflict' OR v_reason <> 'document_in_active_job' THEN
        RAISE EXCEPTION 'H 抽取在途仍应挡住重复抽取，实际 %/%', v_status, v_reason;
    END IF;

    -- ---------------------------------------------------------------- F 只认完整解析
    INSERT INTO results (tenant_id, document_id, sample_key, data, engine, created_at) VALUES
        (v_tenant, v_document, 'parse', '{"markdown":"old whole"}', '{}', NOW() - INTERVAL '5 hours');
    -- 未解读图片一类的 incomplete 仍是整份文件
    INSERT INTO results (tenant_id, document_id, sample_key, data, engine, created_at) VALUES
        (v_tenant, v_document, 'parse',
         '{"engine":{"coverage":{"status":"incomplete","reason":"uninterpreted_visual_content","requested_page_numbers":null}}}',
         '{}', NOW() - INTERVAL '4 hours')
    RETURNING id INTO v_whole;
    INSERT INTO results (tenant_id, document_id, sample_key, data, engine, created_at) VALUES
        (v_tenant, v_document, 'parse', '{"engine":{"coverage":{"reason":"page_ranges_requested"}}}', '{}',
         NOW() - INTERVAL '3 hours'),
        (v_tenant, v_document, 'parse', '{}', '{"source_routing":{"mode":"fill"}}', NOW() - INTERVAL '2 hours'),
        (v_tenant, v_document, 'parse',
         '{"engine":{"coverage":{"reason":"uninterpreted_visual_content","requested_page_numbers":[1,2]}}}', '{}',
         NOW() - INTERVAL '1 hour');

    UPDATE processing_jobs SET status = 'processing', locked_by = 'w', attempts = 1 WHERE job_id = v_first.job_id;
    SELECT out_status, out_parse_result_id INTO v_status, v_id
    FROM bind_capability_parse_result(v_first.job_id, 'w', 1);
    IF v_status <> 'bound' OR v_id <> v_whole THEN
        RAISE EXCEPTION 'F 应跳过部分页的解析、绑定最新的完整解析，实际 % %', v_status, v_id;
    END IF;
    SELECT out_status INTO v_status FROM commit_capability_job(v_first.job_id, 'w', 1, 'ok', NULL, '{}', v_engine, v_whole);
    IF v_status <> 'completed' THEN RAISE EXCEPTION 'F 交卷应 completed，实际 %', v_status; END IF;
    IF (SELECT usage FROM processing_jobs WHERE job_id = v_first.job_id)
       IS DISTINCT FROM '{"input_tokens":10,"output_tokens":5,"total_tokens":15,"model_requests":2}'::jsonb THEN
        RAISE EXCEPTION 'F 完成交卷应记用量';
    END IF;

    -- ---------------------------------------------------------------- G 任务内解析
    SELECT job_id INTO v_job FROM pg_temp.admit('classify', v_tenant, v_user, false, v_partial_document, 'r');
    SELECT job_id INTO v_job2 FROM pg_temp.admit('split', v_tenant, v_user, false, v_partial_document, 'r');
    UPDATE processing_jobs SET status = 'processing', locked_by = 'w', attempts = 1 WHERE job_id IN (v_job, v_job2);
    INSERT INTO results (tenant_id, document_id, sample_key, data, engine) VALUES
        (v_tenant, v_partial_document, 'parse', v_partial, '{}');
    SELECT out_status INTO v_status FROM bind_capability_parse_result(v_job, 'w', 1);
    IF v_status <> 'unavailable' THEN RAISE EXCEPTION 'G 只有部分页解析时应 unavailable，实际 %', v_status; END IF;

    SELECT out_status INTO v_status FROM commit_capability_parse_result(v_job, 'other', 1, v_partial, '{}');
    IF v_status <> 'stale_token' OR EXISTS (SELECT 1 FROM results WHERE job_id = v_job) THEN
        RAISE EXCEPTION 'G 失效令牌不得写解析结果，实际 %', v_status;
    END IF;
    SELECT out_status, out_parse_result_id INTO v_status, v_parse
    FROM commit_capability_parse_result(v_job, 'w', 1, v_partial, '{"name":"gate"}');
    IF v_status <> 'bound' OR (SELECT parse_result_id FROM processing_jobs WHERE job_id = v_job) <> v_parse THEN
        RAISE EXCEPTION 'G 任务内解析应写入并绑定，实际 %', v_status;
    END IF;
    SELECT out_status, out_parse_result_id INTO v_status, v_id
    FROM commit_capability_parse_result(v_job, 'w', 1, v_partial, '{}');
    IF v_status <> 'already_bound' OR v_id <> v_parse
       OR (SELECT count(*) FROM results WHERE job_id = v_job) <> 1 THEN
        RAISE EXCEPTION 'G 重发应 already_bound 且只有一份，实际 %', v_status;
    END IF;
    -- 本任务绑定的部分页解析，重试照读；别的任务仍不认它
    SELECT out_status, out_parse_data, out_reason INTO v_status, v_data, v_reason
    FROM bind_capability_parse_result(v_job, 'w', 1);
    IF v_status <> 'bound' OR v_data <> v_partial OR v_reason <> 'own_parse' THEN
        RAISE EXCEPTION 'G 重试应读回本任务的解析，实际 % %', v_status, v_reason;
    END IF;
    SELECT out_status INTO v_status FROM bind_capability_parse_result(v_job2, 'w', 1);
    IF v_status <> 'unavailable' THEN RAISE EXCEPTION 'G 别的任务不认部分页解析，实际 %', v_status; END IF;

    SELECT out_status INTO v_status
    FROM commit_capability_job(v_job2, 'w', 1, 'failed', 'boom', NULL, v_engine, NULL);
    IF v_status <> 'failed'
       OR (SELECT usage->>'total_tokens' FROM processing_jobs WHERE job_id = v_job2) IS DISTINCT FROM '15' THEN
        RAISE EXCEPTION 'G 失败交卷应记用量，实际 %', v_status;
    END IF;

    -- ---------------------------------------------------------------- E 幂等键 24 小时后可重用
    UPDATE job_requests SET created_at = NOW() - INTERVAL '25 hours' WHERE tenant_id = v_tenant;
    SELECT * INTO v_again FROM pg_temp.admit('classify', v_tenant, v_user, false, v_document, 'fresh', 'k1');
    IF v_again.status <> 'ok' THEN RAISE EXCEPTION 'E 过期键应可重用，实际 %', v_again; END IF;

    -- ---------------------------------------------------------------- P 权限
    IF EXISTS (
        SELECT 1 FROM pg_proc p
        WHERE p.proname IN ('admit_sorting_request', 'commit_capability_parse_result',
                            'bind_capability_parse_result', 'commit_capability_job', 'admit_extract_request')
          AND (has_function_privilege('anon', p.oid, 'EXECUTE')
               OR has_function_privilege('authenticated', p.oid, 'EXECUTE')
               OR NOT has_function_privilege('service_role', p.oid, 'EXECUTE'))
    ) THEN
        RAISE EXCEPTION 'P 这些函数只对 service_role 开放';
    END IF;

    RAISE NOTICE 'SORTING REQUESTS OK: 受理、幂等、复用、上限、完整解析绑定、任务内解析、用量与抽取去重';
END $$;
ROLLBACK;
