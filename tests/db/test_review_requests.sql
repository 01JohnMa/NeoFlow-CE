-- 066：Review 受理、按文档绑定解析、交卷、人工结论与删除文档（迁移链库）。
BEGIN;

CREATE FUNCTION pg_temp.admit(
    p_tenant uuid, p_user uuid, p_admin boolean, p_documents uuid[],
    p_rules text DEFAULT 'r', p_key text DEFAULT NULL, p_cap int DEFAULT 100
) RETURNS TABLE (status text, request_id uuid, job_id uuid, reason text) LANGUAGE sql AS $$
    SELECT * FROM admit_review_request(
        p_tenant, p_user, p_admin, p_documents,
        jsonb_build_object('capability', 'review', 'spec_version', '1',
                           'effective_params', jsonb_build_object('rules', p_rules),
                           'documents', to_jsonb(p_documents)),
        NULL, NULL, p_key, p_rules || ':' || COALESCE(p_documents::text, ''), 'gate', p_cap, NULL);
$$;

DO $$
DECLARE
    v_tenant uuid;
    v_other uuid;
    v_user uuid := gen_random_uuid();
    a uuid; b uuid; c uuid; v_foreign uuid;
    v_first record;
    v_again record;
    v_count int;
    v_job uuid;
    v_job2 uuid;
    v_a_parse uuid;
    v_b_parse uuid;
    v_status text;
    v_reason text;
    v_id uuid;
    v_partial jsonb := '{"pages":[],"engine":{"coverage":{"reason":"page_ranges_requested","requested_page_numbers":[1]}}}';
    v_whole jsonb := '{"pages":[]}';
    v_engine jsonb := '{"capability":"review","usage":{"input_tokens":10,"output_tokens":5,"model_requests":2}}';
BEGIN
    INSERT INTO tenants (name, code) VALUES ('review-gate', 'review-gate') RETURNING id INTO v_tenant;
    INSERT INTO tenants (name, code) VALUES ('review-other', 'review-other') RETURNING id INTO v_other;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('a.pdf', '/tmp/a.pdf', v_tenant, v_user) RETURNING id INTO a;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('b.pdf', '/tmp/b.pdf', v_tenant, v_user) RETURNING id INTO b;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('c.pdf', '/tmp/c.pdf', v_tenant, v_user) RETURNING id INTO c;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('f.pdf', '/tmp/f.pdf', v_other, v_user) RETURNING id INTO v_foreign;

    -- ---------------------------------------------------------------- A 受理
    SELECT * INTO v_first FROM pg_temp.admit(v_tenant, v_user, true, ARRAY[a, v_foreign]);
    IF v_first.status <> 'not_found' THEN RAISE EXCEPTION 'A 混入别的租户文档应 not_found，实际 %', v_first; END IF;
    SELECT * INTO v_first FROM pg_temp.admit(v_tenant, gen_random_uuid(), false, ARRAY[a, b]);
    IF v_first.status <> 'not_found' THEN RAISE EXCEPTION 'A 别人的文档应 not_found，实际 %', v_first; END IF;
    SELECT * INTO v_first FROM pg_temp.admit(v_tenant, v_user, false, '{}');
    IF v_first.status <> 'invalid' THEN RAISE EXCEPTION 'A 空清单应 invalid'; END IF;
    SELECT * INTO v_first FROM pg_temp.admit(v_tenant, v_user, false, ARRAY[a, a]);
    IF v_first.status <> 'invalid' THEN RAISE EXCEPTION 'A 重复文档应 invalid'; END IF;
    SELECT * INTO v_first FROM pg_temp.admit(v_tenant, v_user, false,
        ARRAY(SELECT gen_random_uuid() FROM generate_series(1, 11)));
    IF v_first.status <> 'invalid' THEN RAISE EXCEPTION 'A 超过 10 份应 invalid'; END IF;

    SELECT * INTO v_first FROM pg_temp.admit(v_tenant, v_user, false, ARRAY[b, a], 'r', 'k1');
    IF v_first.status <> 'ok' OR NOT EXISTS (
        SELECT 1 FROM processing_jobs WHERE job_id = v_first.job_id AND document_ids = ARRAY[b, a]
          AND execution_spec->>'capability' = 'review') THEN
        RAISE EXCEPTION 'A 受理应按给定顺序写入，实际 %', v_first;
    END IF;
    SELECT * INTO v_again FROM pg_temp.admit(v_tenant, v_user, false, ARRAY[b, a], 'r', 'k1');
    IF v_again.status <> 'reused' OR v_again.job_id <> v_first.job_id OR v_again.reason <> 'idempotent_replay' THEN
        RAISE EXCEPTION 'A 同键重放应拿回原任务，实际 %', v_again;
    END IF;
    SELECT * INTO v_again FROM pg_temp.admit(v_tenant, v_user, false, ARRAY[a, b], 'r', 'k1');
    IF v_again.status <> 'conflict' THEN RAISE EXCEPTION 'A 同键换了顺序应 conflict，实际 %', v_again; END IF;
    SELECT * INTO v_again FROM pg_temp.admit(v_tenant, v_user, false, ARRAY[b, a], 'r', 'k2');
    IF v_again.job_id <> v_first.job_id OR v_again.reason <> 'active_request_reused' THEN
        RAISE EXCEPTION 'A 在途复用，实际 %', v_again;
    END IF;
    SELECT count(*) INTO v_count FROM processing_jobs WHERE tenant_id = v_tenant AND status IN ('queued', 'processing');
    SELECT * INTO v_again FROM pg_temp.admit(v_tenant, v_user, false, ARRAY[a, b], 'r', 'k3', v_count);
    IF v_again.status <> 'limit_exceeded'
       OR EXISTS (SELECT 1 FROM job_requests WHERE tenant_id = v_tenant AND idempotency_key = 'k3') THEN
        RAISE EXCEPTION 'A 超上限应拒绝且不留记录，实际 %', v_again;
    END IF;

    -- ---------------------------------------------------------------- B 按文档绑定
    v_job := v_first.job_id;  -- 文档顺序 [b, a]
    UPDATE processing_jobs SET status = 'processing', locked_by = 'w', attempts = 1 WHERE job_id = v_job;
    INSERT INTO results (tenant_id, document_id, sample_key, data, created_at)
    VALUES (v_tenant, a, 'parse', v_whole, NOW() - INTERVAL '1 hour') RETURNING id INTO v_a_parse;
    INSERT INTO results (tenant_id, document_id, sample_key, data) VALUES (v_tenant, a, 'parse', v_partial);
    INSERT INTO results (tenant_id, document_id, sample_key, data) VALUES (v_tenant, b, 'parse', v_partial);

    SELECT out_status INTO v_status FROM bind_review_parse_result(v_job, 'other', 1, a);
    IF v_status <> 'stale_token' THEN RAISE EXCEPTION 'B 失效令牌应 stale_token，实际 %', v_status; END IF;
    SELECT out_status INTO v_status FROM bind_review_parse_result(v_job, 'w', 1, c);
    IF v_status <> 'invalid' THEN RAISE EXCEPTION 'B 任务外的文档应 invalid，实际 %', v_status; END IF;
    SELECT out_status, out_parse_result_id INTO v_status, v_id FROM bind_review_parse_result(v_job, 'w', 1, a);
    IF v_status <> 'bound' OR v_id <> v_a_parse THEN
        RAISE EXCEPTION 'B 应跳过部分页解析、绑定完整解析，实际 % %', v_status, v_id;
    END IF;
    -- a 不是第一份文档：parse_result_id 仍为空
    IF (SELECT parse_result_id FROM processing_jobs WHERE job_id = v_job) IS NOT NULL THEN
        RAISE EXCEPTION 'B 只有第一份文档的绑定写进 parse_result_id';
    END IF;
    SELECT out_status INTO v_status FROM bind_review_parse_result(v_job, 'w', 1, b);
    IF v_status <> 'unavailable' THEN RAISE EXCEPTION 'B 只有部分页解析应 unavailable，实际 %', v_status; END IF;

    -- ---------------------------------------------------------------- C 有文档没绑定时拒绝交卷
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_review_job(v_job, 'w', 1, 'ok', NULL, '{}', v_engine, NULL);
    IF v_status <> 'invalid' OR v_reason <> 'parse_binding_missing' THEN
        RAISE EXCEPTION 'C 未绑齐应拒绝，实际 %/%', v_status, v_reason;
    END IF;

    SELECT out_status INTO v_status FROM commit_review_parse_result(v_job, 'other', 1, b, v_whole, '{}');
    IF v_status <> 'stale_token' THEN RAISE EXCEPTION 'C 失效令牌不得写解析，实际 %', v_status; END IF;
    SELECT out_status, out_parse_result_id INTO v_status, v_b_parse
    FROM commit_review_parse_result(v_job, 'w', 1, b, v_whole, '{}');
    IF v_status <> 'bound' OR (SELECT parse_result_id FROM processing_jobs WHERE job_id = v_job) <> v_b_parse THEN
        RAISE EXCEPTION 'C 第一份文档解析应写入并绑定，实际 %', v_status;
    END IF;
    SELECT out_status, out_parse_result_id INTO v_status, v_id
    FROM commit_review_parse_result(v_job, 'w', 1, b, v_whole, '{}');
    IF v_status <> 'already_bound' OR v_id <> v_b_parse THEN RAISE EXCEPTION 'C 重发应 already_bound'; END IF;
    SELECT out_status, out_reason INTO v_status, v_reason FROM bind_review_parse_result(v_job, 'w', 1, b);
    IF v_status <> 'bound' OR v_reason <> 'own_parse' THEN
        RAISE EXCEPTION 'C 重试读回本任务解析，实际 %/%', v_status, v_reason;
    END IF;

    SELECT out_status INTO v_status FROM commit_review_job(v_job, 'w', 1, 'ok', NULL, '{}', v_engine, v_b_parse);
    IF v_status <> 'completed' OR (SELECT usage->>'total_tokens' FROM processing_jobs WHERE job_id = v_job) <> '15' THEN
        RAISE EXCEPTION 'C 绑齐后应 completed 并记用量，实际 %', v_status;
    END IF;
    SELECT out_status INTO v_status FROM commit_review_job(v_job, 'w', 1, 'ok', NULL, '{}', v_engine, v_b_parse);
    IF v_status <> 'already_committed' THEN RAISE EXCEPTION 'C 重放应 already_committed，实际 %', v_status; END IF;

    -- ---------------------------------------------------------------- D 一个任务解析两份文档
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('d.pdf', '/tmp/d.pdf', v_tenant, v_user) RETURNING id INTO v_id;
    SELECT job_id INTO v_job2 FROM pg_temp.admit(v_tenant, v_user, false, ARRAY[c, v_id]);
    UPDATE processing_jobs SET status = 'processing', locked_by = 'w', attempts = 1 WHERE job_id = v_job2;
    PERFORM 1 FROM commit_review_parse_result(v_job2, 'w', 1, c, v_whole, '{}');
    SELECT out_status INTO v_status FROM commit_review_parse_result(v_job2, 'w', 1, v_id, v_whole, '{}');
    IF v_status <> 'bound' OR (SELECT count(*) FROM results WHERE job_id = v_job2 AND sample_key = 'parse') <> 2 THEN
        RAISE EXCEPTION 'D 一个任务应能写两份文档的解析，实际 %', v_status;
    END IF;

    -- 在途任务引用的文档（包括第二份）不能删
    SELECT out_status, out_reason INTO v_status, v_reason FROM delete_document_guarded(v_id, v_user, false);
    IF v_status <> 'conflict' OR v_reason <> 'document_in_active_job' THEN
        RAISE EXCEPTION 'D 在途审核的文档应拒绝删除，实际 %/%', v_status, v_reason;
    END IF;
    SELECT out_status INTO v_status
    FROM commit_review_job(v_job2, 'w', 1, 'failed', 'boom', NULL, v_engine, NULL);
    IF v_status <> 'failed' THEN RAISE EXCEPTION 'D 失败交卷，实际 %', v_status; END IF;

    -- ---------------------------------------------------------------- E 人工结论
    INSERT INTO review_decisions (job_id, check_no, tenant_id, status, note, decided_by)
    VALUES (v_job, 0, v_tenant, 'pass', '已核对', v_user);
    BEGIN
        INSERT INTO review_decisions (job_id, check_no, tenant_id, status, decided_by)
        VALUES (v_job, 0, v_tenant, 'fail', v_user);
        RAISE EXCEPTION 'E 同一审核点只能有一条';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO review_decisions (job_id, check_no, tenant_id, status, decided_by)
        VALUES (v_job, 1, v_tenant, 'undetermined', v_user);
        RAISE EXCEPTION 'E 人工结论只有三种';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO review_decisions (job_id, check_no, tenant_id, status, note, decided_by)
        VALUES (v_job, 1, v_tenant, 'pass', repeat('x', 2001), v_user);
        RAISE EXCEPTION 'E 备注最多 2000 字';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    -- ---------------------------------------------------------------- F 任务结束后删除文档
    SELECT out_status INTO v_status FROM delete_document_guarded(b, v_user, false);
    IF v_status <> 'ok' THEN RAISE EXCEPTION 'F 结束后应可删除第一份文档，实际 %', v_status; END IF;
    SELECT out_status INTO v_status FROM delete_document_guarded(v_id, v_user, false);
    IF v_status <> 'ok' THEN RAISE EXCEPTION 'F 结束后应可删除后面的文档，实际 %', v_status; END IF;
    SELECT out_status INTO v_status FROM delete_document_guarded(c, v_user, false);
    IF v_status <> 'ok' THEN RAISE EXCEPTION 'F 同一任务的两份解析都能随文档删除而置空，实际 %', v_status; END IF;
    IF NOT EXISTS (SELECT 1 FROM results WHERE job_id = v_job AND sample_key = 'default')
       OR (SELECT count(*) FROM results WHERE job_id = v_job2 AND sample_key = 'parse' AND document_id IS NULL) <> 2 THEN
        RAISE EXCEPTION 'F 审核结果应保留，解析行的 document_id 置空';
    END IF;
    DELETE FROM processing_jobs WHERE job_id = v_job;
    IF EXISTS (SELECT 1 FROM review_decisions WHERE job_id = v_job) THEN
        RAISE EXCEPTION 'F 删任务应级联删结论';
    END IF;

    -- ---------------------------------------------------------------- G 旧的单文档解析写入仍按任务幂等
    INSERT INTO processing_jobs (job_id, tenant_id, status, stage, document_ids, locked_by, attempts)
    VALUES (gen_random_uuid(), v_tenant, 'processing', 'parsing', ARRAY[a], 'w', 1) RETURNING job_id INTO v_job;
    SELECT out_status INTO v_status FROM commit_parse_job(v_job, 'w', 1, 'ok', NULL, v_whole);
    IF v_status <> 'completed' THEN RAISE EXCEPTION 'G commit_parse_job 应 completed，实际 %', v_status; END IF;
    INSERT INTO processing_jobs (job_id, tenant_id, status, stage, document_ids, locked_by, attempts)
    VALUES (gen_random_uuid(), v_tenant, 'processing', 'parsing', ARRAY[a], 'w', 1) RETURNING job_id INTO v_job;
    SELECT out_status INTO v_status FROM commit_extract_parse_result(v_job, 'w', 1, v_whole, '{}');
    IF v_status <> 'bound' THEN RAISE EXCEPTION 'G commit_extract_parse_result 应 bound，实际 %', v_status; END IF;

    -- ---------------------------------------------------------------- P 权限
    IF EXISTS (
        SELECT 1 FROM pg_proc p
        WHERE p.proname IN ('latest_complete_parse_result', 'admit_review_request', 'bind_review_parse_result',
                            'commit_review_parse_result', 'commit_review_job', 'bind_capability_parse_result',
                            'commit_parse_job', 'commit_extract_parse_result')
          AND (has_function_privilege('anon', p.oid, 'EXECUTE')
               OR has_function_privilege('authenticated', p.oid, 'EXECUTE')
               OR NOT has_function_privilege('service_role', p.oid, 'EXECUTE'))
    ) THEN
        RAISE EXCEPTION 'P 这些函数只对 service_role 开放';
    END IF;
    IF has_table_privilege('anon', 'review_decisions', 'SELECT')
       OR has_table_privilege('authenticated', 'review_decisions', 'SELECT') THEN
        RAISE EXCEPTION 'P review_decisions 只对 service_role 开放';
    END IF;

    RAISE NOTICE 'REVIEW REQUESTS OK: 受理、按文档绑定、交卷、删除、人工结论与权限';
END $$;
ROLLBACK;
