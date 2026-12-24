-- Parse 受理的"活动请求冲突"检查只能看 parse 请求行（job_requests.capability = 'parse'）。
-- 在已迁移的库上执行，整段事务回滚：
--   psql "$NEOFLOW_TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -f tests/db/test_parse_conflict_capability.sql
--
-- 背景：admit_parse_request 的冲突扫描按 request_id 关联 job_requests 与 processing_jobs，
-- 原先没有 capability 条件。今天它无害，只因 job_requests.capability 的 CHECK 只放行 'parse'。
-- 一旦别的 capability（例如 extract）也写 job_requests，同一文档上的活动 extract 请求会被
-- 当成冲突，甚至把 extract 的 Job 当作可复用的 parse Job 返回给调用方。本文件在回滚事务里
-- 放宽该 CHECK，让 extract 请求行可以存在，再证明：
--   T0  记录当前 CHECK 是否还只放行 parse（只提示，不判定）
--   T1  同文档的活动 extract 请求不会让 parse 受理误判冲突
--   T2  extract 请求不会被当成可复用的 parse 请求，它的 Job 不会被返回
--   T3  extract 请求行在场时，parse 对 parse 的冲突与复用行为不变
--   T4  受理之后 extract 与 parse 两个 Job 各归各的请求，extract 侧不受影响
--
-- T1-T4 不依赖 CHECK 当前的定义：它只放行 parse 时，下面在事务里放宽它；它已被放宽时，
-- 这几条就是在真实约束下直接成立。约束哪天放宽，这个文件不用改。
BEGIN;

-- T0：约束现在还挡不挡非 parse 行。挡着，说明冲突扫描缺 capability 条件暂时无害。
DO $$
DECLARE
    v_tenant uuid;
    v_requester uuid := gen_random_uuid();
BEGIN
    INSERT INTO tenants (name, code) VALUES ('parse-conflict-capability-probe', 'parse-conflict-capability-probe')
    RETURNING id INTO v_tenant;
    BEGIN
        INSERT INTO job_requests (tenant_id, requester_id, capability, request_fingerprint, policy_version)
        VALUES (v_tenant, v_requester, 'classify', 'probe', 't0');
        RAISE NOTICE 'T0 job_requests 现在允许非 parse 行：capability 条件已经在承重';
    EXCEPTION WHEN check_violation THEN
        RAISE NOTICE 'T0 job_requests 仍只放行 parse：冲突扫描缺 capability 条件之所以无害，全靠这条约束';
    END;
END $$;

-- 只在本事务内放宽 capability CHECK（如果还有），模拟 extract 请求行可以存在的情形。
DO $$
DECLARE
    v_constraint text;
BEGIN
    SELECT conname INTO v_constraint
    FROM pg_constraint
    WHERE conrelid = 'public.job_requests'::regclass
      AND contype = 'c'
      AND pg_get_constraintdef(oid) ILIKE '%capability%';
    IF v_constraint IS NOT NULL THEN
        EXECUTE format('ALTER TABLE public.job_requests DROP CONSTRAINT %I', v_constraint);
    END IF;
END $$;

DO $$
DECLARE
    v_tenant uuid;
    v_requester uuid := gen_random_uuid();
    v_doc_conflict uuid;
    v_doc_reuse uuid;
    v_doc_parse uuid;
    v_extract_request uuid;
    v_extract_job uuid := gen_random_uuid();
    v_reuse_request uuid;
    v_reuse_job uuid := gen_random_uuid();
    v_parse_doc_extract_request uuid;
    v_parse_doc_extract_job uuid := gen_random_uuid();
    v_parse_request uuid;
    v_parse_jobs uuid[];
    v_spec_a jsonb := '{"capability":"parse","spec_version":"1","input_selection":{},'
                       '"effective_params":{"parse_mode":"pipeline"},"policy_version":"t"}'::jsonb;
    v_spec_b jsonb := '{"capability":"parse","spec_version":"1","input_selection":{},'
                       '"effective_params":{"parse_mode":"vlm"},"policy_version":"t"}'::jsonb;
    v_res record;
    v_total int;
    v_extract_untouched int;
BEGIN
    INSERT INTO tenants (name, code) VALUES ('parse-conflict-capability', 'parse-conflict-capability')
    RETURNING id INTO v_tenant;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('conflict.pdf', '/tmp/parse-conflict-capability/conflict.pdf', v_tenant, v_requester)
    RETURNING id INTO v_doc_conflict;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('reuse.pdf', '/tmp/parse-conflict-capability/reuse.pdf', v_tenant, v_requester)
    RETURNING id INTO v_doc_reuse;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('parse.pdf', '/tmp/parse-conflict-capability/parse.pdf', v_tenant, v_requester)
    RETURNING id INTO v_doc_parse;

    -- 活动的 extract 请求：与 parse 请求行同表同形，只有 capability 不同。
    INSERT INTO job_requests (tenant_id, requester_id, capability, request_fingerprint, request_payload, policy_version)
    VALUES (v_tenant, v_requester, 'extract', 'fp-extract', v_spec_a, 't')
    RETURNING request_id INTO v_extract_request;
    INSERT INTO processing_jobs (job_id, status, tenant_id, created_by, document_ids, execution_spec, request_id)
    VALUES (v_extract_job, 'queued', v_tenant, v_requester, ARRAY[v_doc_conflict],
            '{"capability":"extract"}'::jsonb, v_extract_request);

    -- T1：同一文档上有活动 extract 请求，parse 受理必须照常成功。
    SELECT * INTO v_res FROM admit_parse_request(
        v_tenant, v_requester, false, ARRAY[v_doc_conflict], v_spec_b, NULL, 'fp-parse-b', 't', 50, 30, NULL::uuid);
    IF v_res.out_status <> 'ok' THEN
        RAISE EXCEPTION 'T1 active extract request must not block parse admission, got %/%',
            v_res.out_status, v_res.out_reason;
    END IF;
    IF v_res.out_request_id = v_extract_request OR v_extract_job = ANY (v_res.out_job_ids) THEN
        RAISE EXCEPTION 'T1 parse admission returned the extract request or its Job';
    END IF;

    -- T2：发起人、指纹、冻结规格、文档集合全部相同的 extract 请求，不得被当成 parse 的复用来源。
    INSERT INTO job_requests (tenant_id, requester_id, capability, request_fingerprint, request_payload, policy_version)
    VALUES (v_tenant, v_requester, 'extract', 'fp-same', v_spec_a, 't')
    RETURNING request_id INTO v_reuse_request;
    INSERT INTO processing_jobs (job_id, status, tenant_id, created_by, document_ids, execution_spec, request_id)
    VALUES (v_reuse_job, 'queued', v_tenant, v_requester, ARRAY[v_doc_reuse],
            '{"capability":"extract"}'::jsonb, v_reuse_request);
    SELECT * INTO v_res FROM admit_parse_request(
        v_tenant, v_requester, false, ARRAY[v_doc_reuse], v_spec_a, NULL, 'fp-same', 't', 50, 30, NULL::uuid);
    IF v_res.out_status <> 'ok' THEN
        RAISE EXCEPTION 'T2 extract request was reused as a parse request, got %/%',
            v_res.out_status, v_res.out_reason;
    END IF;
    IF v_res.out_request_id = v_reuse_request OR v_reuse_job = ANY (v_res.out_job_ids) THEN
        RAISE EXCEPTION 'T2 parse admission handed out the extract Job';
    END IF;

    -- T3：extract 请求行在场时，parse 对 parse 的复用与冲突不变。
    INSERT INTO job_requests (tenant_id, requester_id, capability, request_fingerprint, request_payload, policy_version)
    VALUES (v_tenant, v_requester, 'extract', 'fp-extract-3', v_spec_b, 't')
    RETURNING request_id INTO v_parse_doc_extract_request;
    INSERT INTO processing_jobs (job_id, status, tenant_id, created_by, document_ids, execution_spec, request_id)
    VALUES (v_parse_doc_extract_job, 'queued', v_tenant, v_requester, ARRAY[v_doc_parse],
            '{"capability":"extract"}'::jsonb, v_parse_doc_extract_request);

    SELECT * INTO v_res FROM admit_parse_request(
        v_tenant, v_requester, false, ARRAY[v_doc_parse], v_spec_a, NULL, 'fp-parse', 't', 50, 30, NULL::uuid);
    IF v_res.out_status <> 'ok' OR v_res.out_request_id IS NULL THEN
        RAISE EXCEPTION 'T3 setup admission failed: %/%', v_res.out_status, v_res.out_reason;
    END IF;
    v_parse_request := v_res.out_request_id;
    v_parse_jobs := v_res.out_job_ids;

    SELECT * INTO v_res FROM admit_parse_request(
        v_tenant, v_requester, false, ARRAY[v_doc_parse], v_spec_a, NULL, 'fp-parse', 't', 50, 30, NULL::uuid);
    IF v_res.out_status <> 'reused' OR v_res.out_reason <> 'active_request_reused'
       OR v_res.out_request_id <> v_parse_request
       OR v_res.out_job_ids IS DISTINCT FROM v_parse_jobs THEN
        RAISE EXCEPTION 'T3 identical parse request must still reuse the parse request, got %/%',
            v_res.out_status, v_res.out_reason;
    END IF;

    SELECT * INTO v_res FROM admit_parse_request(
        v_tenant, v_requester, false, ARRAY[v_doc_parse], v_spec_b, NULL, 'fp-other', 't', 50, 30, NULL::uuid);
    IF v_res.out_status <> 'conflict' OR v_res.out_reason <> 'input_overlaps_active_request'
       OR v_res.out_request_id <> v_parse_request THEN
        RAISE EXCEPTION 'T3 overlapping parse request with a different spec must still conflict with the parse request, got %/%',
            v_res.out_status, v_res.out_reason;
    END IF;

    -- T4：extract 与 parse 两个 Job 并存，各归各的请求，extract 侧一行未动。
    SELECT count(*),
           count(*) FILTER (WHERE job_id = v_extract_job AND request_id = v_extract_request
                              AND status = 'queued' AND stage = 'queued' AND locked_by IS NULL)
      INTO v_total, v_extract_untouched
      FROM processing_jobs
     WHERE tenant_id = v_tenant AND document_ids @> ARRAY[v_doc_conflict];
    IF v_total <> 2 OR v_extract_untouched <> 1 THEN
        RAISE EXCEPTION 'T4 expected the extract Job untouched beside one parse Job, got % jobs / % intact',
            v_total, v_extract_untouched;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM processing_jobs j JOIN job_requests jr ON jr.request_id = j.request_id
         WHERE j.tenant_id = v_tenant AND j.document_ids @> ARRAY[v_doc_conflict]
           AND j.job_id <> v_extract_job AND jr.capability = 'parse') THEN
        RAISE EXCEPTION 'T4 the parse Job is not attached to a parse request';
    END IF;

    RAISE NOTICE 'PARSE CONFLICT CAPABILITY OK: conflict scan reasons over parse request rows only';
END $$;

ROLLBACK;
