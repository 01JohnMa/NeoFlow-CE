DO $$
DECLARE
    value JSONB;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'processing_jobs' AND column_name = 'usage'
    ) THEN
        RAISE EXCEPTION 'processing_jobs.usage is missing';
    END IF;
    SELECT normalize_processing_usage('{"input_tokens": 7, "output_tokens": 3, "model_requests": 2}'::jsonb)
    INTO value;
    IF value <> '{"input_tokens": 7, "output_tokens": 3, "total_tokens": 10, "model_requests": 2}'::jsonb THEN
        RAISE EXCEPTION 'usage normalization mismatch: %', value;
    END IF;
END;
$$;

-- 抽取交卷在成功和失败时都写入用量（经 058 外层包装）
DO $$
DECLARE
    v_tenant uuid;
    v_document uuid;
    v_parse uuid;
    v_ok uuid := gen_random_uuid();
    v_failed uuid := gen_random_uuid();
    v_status text;
    v_usage jsonb;
BEGIN
    INSERT INTO tenants(name) VALUES ('usage-gate') RETURNING id INTO v_tenant;
    INSERT INTO documents(tenant_id, user_id, file_path)
    VALUES (v_tenant, gen_random_uuid(), '/tmp/usage-gate.pdf') RETURNING id INTO v_document;

    INSERT INTO results(tenant_id, job_id, document_id, sample_key, data, engine)
    VALUES (v_tenant, v_ok, v_document, 'parse', '{"markdown":"s","pages":[]}', '{"name":"parse"}')
    RETURNING id INTO v_parse;
    INSERT INTO processing_jobs(job_id, status, stage, document_ids, tenant_id, locked_by, attempts,
                                parse_result_id, execution_budget)
    VALUES (v_ok, 'processing', 'llm', ARRAY[v_document], v_tenant, 'w', 1, v_parse,
            '{"max_requests":3,"requests_used":0,"deadline":"2099-01-01T00:00:00Z"}');
    SELECT out_status INTO v_status FROM commit_extract_job(
        v_ok, 'w', 1, 'ok', NULL, '{"x":1}'::jsonb,
        '{"name":"e","usage":{"requests":3,"input_tokens":10,"output_tokens":5,"model_requests":2,"calls":[]}}'::jsonb);
    SELECT usage INTO v_usage FROM processing_jobs WHERE job_id = v_ok;
    IF v_status <> 'completed'
       OR v_usage <> '{"input_tokens":10,"output_tokens":5,"total_tokens":15,"model_requests":2}'::jsonb THEN
        RAISE EXCEPTION 'completed commit usage mismatch: %/%', v_status, v_usage;
    END IF;

    INSERT INTO processing_jobs(job_id, status, stage, document_ids, tenant_id, locked_by, attempts)
    VALUES (v_failed, 'processing', 'llm', ARRAY[v_document], v_tenant, 'w', 1);
    SELECT out_status INTO v_status FROM commit_extract_job(
        v_failed, 'w', 1, 'failed', 'boom', NULL,
        '{"usage":{"input_tokens":3,"output_tokens":1,"model_requests":1}}'::jsonb);
    SELECT usage INTO v_usage FROM processing_jobs WHERE job_id = v_failed;
    IF v_status <> 'failed'
       OR v_usage <> '{"input_tokens":3,"output_tokens":1,"total_tokens":4,"model_requests":1}'::jsonb THEN
        RAISE EXCEPTION 'failed commit usage mismatch: %/%', v_status, v_usage;
    END IF;
    RAISE NOTICE 'USAGE COMMIT OK';
END;
$$;
