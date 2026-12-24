-- 067：比对的受理；按文档绑定解析与交卷沿用 066（迁移链库）。
BEGIN;

CREATE FUNCTION pg_temp.admit(
    p_tenant uuid, p_user uuid, p_documents uuid[], p_capability text DEFAULT 'compare',
    p_key text DEFAULT NULL, p_configuration uuid DEFAULT NULL
) RETURNS TABLE (status text, request_id uuid, job_id uuid, reason text) LANGUAGE sql AS $$
    SELECT * FROM admit_review_request(
        p_tenant, p_user, false, p_documents,
        jsonb_build_object('capability', p_capability, 'spec_version', '1',
                           'documents', to_jsonb(p_documents)),
        p_configuration, NULL, p_key,
        COALESCE(p_capability, '') || ':' || p_documents::text, 'gate', 100, NULL);
$$;

DO $$
DECLARE
    v_tenant uuid;
    v_user uuid := gen_random_uuid();
    a uuid; b uuid; c uuid;
    v_first record;
    v_again record;
    v_job uuid;
    v_parse uuid;
    v_status text;
    v_reason text;
    v_whole jsonb := '{"pages":[]}';
    v_engine jsonb := '{"capability":"compare","usage":{"input_tokens":0,"output_tokens":0,"model_requests":0}}';
BEGIN
    INSERT INTO tenants (name, code) VALUES ('compare-gate', 'compare-gate') RETURNING id INTO v_tenant;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('a.pdf', '/tmp/a.pdf', v_tenant, v_user) RETURNING id INTO a;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('b.pdf', '/tmp/b.pdf', v_tenant, v_user) RETURNING id INTO b;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('c.pdf', '/tmp/c.pdf', v_tenant, v_user) RETURNING id INTO c;

    -- ---------------------------------------------------------------- A 受理
    SELECT * INTO v_first FROM pg_temp.admit(v_tenant, v_user, ARRAY[a]);
    IF v_first.status <> 'invalid' OR v_first.reason <> 'document_count_invalid' THEN
        RAISE EXCEPTION 'A 一份文档应拒绝，实际 %', v_first;
    END IF;
    SELECT * INTO v_first FROM pg_temp.admit(v_tenant, v_user, ARRAY[a, b, c]);
    IF v_first.status <> 'invalid' OR v_first.reason <> 'document_count_invalid' THEN
        RAISE EXCEPTION 'A 三份文档应拒绝，实际 %', v_first;
    END IF;
    SELECT * INTO v_first FROM pg_temp.admit(v_tenant, v_user, ARRAY[a, b], 'compare', NULL, gen_random_uuid());
    IF v_first.status <> 'invalid' OR v_first.reason <> 'configuration_not_allowed' THEN
        RAISE EXCEPTION 'A 比对不带配置，实际 %', v_first;
    END IF;
    SELECT * INTO v_first FROM pg_temp.admit(v_tenant, v_user, ARRAY[a, b], 'classify');
    IF v_first.status <> 'invalid' THEN RAISE EXCEPTION 'A 单文档能力不走这个函数，实际 %', v_first; END IF;
    SELECT * INTO v_first FROM pg_temp.admit(v_tenant, v_user, ARRAY[a, b], NULL);
    IF v_first.status <> 'invalid' THEN RAISE EXCEPTION 'A 缺能力名应 invalid，实际 %', v_first; END IF;

    SELECT * INTO v_first FROM pg_temp.admit(v_tenant, v_user, ARRAY[b, a], 'compare', 'k1');
    IF v_first.status <> 'ok' OR NOT EXISTS (
        SELECT 1 FROM job_requests r JOIN processing_jobs j ON j.request_id = r.request_id
        WHERE j.job_id = v_first.job_id AND r.capability = 'compare' AND j.document_ids = ARRAY[b, a]) THEN
        RAISE EXCEPTION 'A 受理应记为 compare 并保持顺序，实际 %', v_first;
    END IF;
    SELECT * INTO v_again FROM pg_temp.admit(v_tenant, v_user, ARRAY[b, a], 'compare', 'k1');
    IF v_again.job_id <> v_first.job_id OR v_again.reason <> 'idempotent_replay' THEN
        RAISE EXCEPTION 'A 同键重放应拿回原任务，实际 %', v_again;
    END IF;
    SELECT * INTO v_again FROM pg_temp.admit(v_tenant, v_user, ARRAY[b, a], 'compare', 'k2');
    IF v_again.job_id <> v_first.job_id OR v_again.reason <> 'active_request_reused' THEN
        RAISE EXCEPTION 'A 在途复用，实际 %', v_again;
    END IF;
    -- 幂等键按能力分开：审核用同一个键是另一个任务
    SELECT * INTO v_again FROM pg_temp.admit(v_tenant, v_user, ARRAY[b, a], 'review', 'k1');
    IF v_again.status <> 'ok' OR v_again.job_id = v_first.job_id THEN
        RAISE EXCEPTION 'A 审核不应复用比对任务，实际 %', v_again;
    END IF;

    -- ---------------------------------------------------------------- B 绑定与交卷
    v_job := v_first.job_id;  -- 文档顺序 [b, a]
    UPDATE processing_jobs SET status = 'processing', locked_by = 'w', attempts = 1 WHERE job_id = v_job;
    INSERT INTO results (tenant_id, document_id, sample_key, data) VALUES (v_tenant, b, 'parse', v_whole);
    SELECT out_status, out_parse_result_id INTO v_status, v_parse FROM bind_review_parse_result(v_job, 'w', 1, b);
    IF v_status <> 'bound' THEN RAISE EXCEPTION 'B 应绑定已有解析，实际 %', v_status; END IF;
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_review_job(v_job, 'w', 1, 'ok', NULL, '{}', v_engine, v_parse);
    IF v_status <> 'invalid' OR v_reason <> 'parse_binding_missing' THEN
        RAISE EXCEPTION 'B 有一份没绑定应拒绝交卷，实际 %/%', v_status, v_reason;
    END IF;
    SELECT out_status INTO v_status FROM commit_review_parse_result(v_job, 'w', 1, a, v_whole, '{}');
    IF v_status <> 'bound' THEN RAISE EXCEPTION 'B 第二份在任务内解析，实际 %', v_status; END IF;
    SELECT out_status INTO v_status FROM commit_review_job(v_job, 'w', 1, 'ok', NULL, '{}', v_engine, v_parse);
    IF v_status <> 'completed'
       OR (SELECT usage->>'total_tokens' FROM processing_jobs WHERE job_id = v_job) <> '0' THEN
        RAISE EXCEPTION 'B 绑齐后应 completed 且用量为零，实际 %', v_status;
    END IF;

    -- ---------------------------------------------------------------- P 权限
    IF EXISTS (
        SELECT 1 FROM pg_proc p
        WHERE p.proname = 'admit_review_request'
          AND (has_function_privilege('anon', p.oid, 'EXECUTE')
               OR has_function_privilege('authenticated', p.oid, 'EXECUTE')
               OR NOT has_function_privilege('service_role', p.oid, 'EXECUTE'))
    ) THEN
        RAISE EXCEPTION 'P admit_review_request 只对 service_role 开放';
    END IF;

    RAISE NOTICE 'COMPARE REQUESTS OK: 受理、绑定、交卷与权限';
END $$;
ROLLBACK;
