-- 066: 审核（Review）的受理、多文档输入绑定与人工结论
--
-- 1. job_requests.capability 与 configurations.type 放开到 review。
-- 2. 一个任务可以有多份文档：解析结果的唯一性从“每个任务一条”改为“每个任务每份文档一条”，
--    两个写解析结果的旧函数跟着改冲突目标（函数体其余部分照旧）。
-- 3. processing_jobs.parse_bindings 按文档记录绑定的解析；第一份文档的绑定同时写进
--    parse_result_id，交卷仍走 commit_capability_job。
-- 4. “最新的完整解析”抽成 latest_complete_parse_result，分类、拆分、审核共用一份判断。
-- 5. 新表 review_decisions 存人工结论。
--
-- 先迁移、后发布：新代码调用本迁移新增的函数。

ALTER TABLE job_requests DROP CONSTRAINT IF EXISTS job_requests_capability_check;
ALTER TABLE job_requests ADD CONSTRAINT job_requests_capability_check
    CHECK (capability IN ('parse', 'classify', 'split', 'review'));

ALTER TABLE configurations DROP CONSTRAINT IF EXISTS configurations_type_check;
ALTER TABLE configurations ADD CONSTRAINT configurations_type_check
    CHECK (type IN ('parse', 'extract', 'classify', 'split', 'composite', 'review'));

ALTER TABLE processing_jobs
    ADD COLUMN IF NOT EXISTS parse_bindings JSONB NOT NULL DEFAULT '{}';
COMMENT ON COLUMN processing_jobs.parse_bindings IS '审核任务按文档固定的解析结果：document_id -> results.id';

CREATE UNIQUE INDEX IF NOT EXISTS uq_results_parse_job_document
    ON results(job_id, document_id)
    WHERE sample_key = 'parse';
DROP INDEX IF EXISTS uq_results_parse_job;

CREATE OR REPLACE FUNCTION commit_parse_job(
    p_job_id UUID,
    p_worker_id TEXT,
    p_attempts INT,
    p_outcome TEXT,
    p_error TEXT,
    p_parse_data JSONB
)
RETURNS TABLE (
    out_status TEXT,
    out_reason TEXT
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_job processing_jobs%ROWTYPE;
    v_document_id UUID;
BEGIN
    SELECT * INTO v_job
    FROM processing_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN QUERY SELECT 'not_found', 'job_unknown';
        RETURN;
    END IF;

    -- 幂等确认：已完成的成功产物不重复写入
    IF v_job.status = 'completed' AND p_outcome = 'ok' THEN
        IF EXISTS (
            SELECT 1 FROM results r
            WHERE r.job_id = p_job_id AND r.sample_key = 'parse'
        ) THEN
            RETURN QUERY SELECT 'already_committed', NULL::TEXT;
            RETURN;
        END IF;
    END IF;

    IF v_job.status <> 'processing' THEN
        RETURN QUERY SELECT 'stale', 'job_not_processing';
        RETURN;
    END IF;

    IF v_job.locked_by IS DISTINCT FROM p_worker_id
       OR v_job.attempts IS DISTINCT FROM p_attempts THEN
        RETURN QUERY SELECT 'stale_token', 'claim_ownership_lost';
        RETURN;
    END IF;

    IF p_outcome = 'ok' THEN
        v_document_id := (v_job.document_ids)[1];
        INSERT INTO results (
            tenant_id, job_id, document_id, config_revision_id,
            sample_key, data
        ) VALUES (
            v_job.tenant_id, p_job_id, v_document_id, NULL,
            'parse', COALESCE(p_parse_data, '{}'::jsonb)
        )
        ON CONFLICT (job_id, document_id) WHERE sample_key = 'parse' DO NOTHING;

        UPDATE processing_jobs
        SET status = 'completed',
            stage = 'completed',
            progress = 100,
            error = NULL,
            finished_at = NOW(),
            updated_at = NOW()
        WHERE job_id = p_job_id;

        RETURN QUERY SELECT 'completed', NULL::TEXT;
    ELSIF p_outcome = 'failed' THEN
        UPDATE processing_jobs
        SET status = 'failed',
            stage = 'failed',
            error = COALESCE(p_error, 'parse_failed'),
            finished_at = NOW(),
            updated_at = NOW()
        WHERE job_id = p_job_id;

        RETURN QUERY SELECT 'failed', NULL::TEXT;
    END IF;

    RETURN QUERY SELECT 'invalid', 'unknown_outcome';
END;
$$;

CREATE OR REPLACE FUNCTION commit_extract_parse_result_before_quality(
    p_job_id UUID,
    p_worker_id TEXT,
    p_attempts INT,
    p_parse_data JSONB,
    p_engine JSONB
)
RETURNS TABLE (out_status TEXT, out_parse_result_id UUID, out_reason TEXT)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_job processing_jobs%ROWTYPE;
    v_document_id UUID;
    v_result_id UUID;
    v_deadline TIMESTAMPTZ;
BEGIN
    SELECT * INTO v_job FROM processing_jobs WHERE job_id = p_job_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'not_found', NULL::UUID, 'job_unknown'; RETURN;
    END IF;

    IF v_job.status <> 'processing'
       OR v_job.locked_by IS DISTINCT FROM p_worker_id
       OR v_job.attempts IS DISTINCT FROM p_attempts THEN
        RETURN QUERY SELECT 'stale_token', NULL::UUID, 'claim_ownership_lost'; RETURN;
    END IF;
    IF v_job.parse_result_id IS NOT NULL THEN
        SELECT id INTO v_result_id FROM results
        WHERE id = v_job.parse_result_id AND job_id = p_job_id AND sample_key = 'parse';
        IF FOUND THEN
            RETURN QUERY SELECT 'already_bound', v_result_id, NULL::TEXT; RETURN;
        END IF;
        RETURN QUERY SELECT 'invalid', NULL::UUID, 'binding_invalid'; RETURN;
    END IF;
    v_deadline := NULLIF(v_job.execution_budget->>'deadline', '')::TIMESTAMPTZ;
    IF v_deadline IS NOT NULL AND NOW() > v_deadline THEN
        RETURN QUERY SELECT 'expired', NULL::UUID, 'deadline_exceeded'; RETURN;
    END IF;
    IF v_job.document_ids IS NULL OR array_length(v_job.document_ids, 1) IS DISTINCT FROM 1 THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, 'document_count_invalid'; RETURN;
    END IF;
    IF p_parse_data IS NULL OR jsonb_typeof(p_parse_data) <> 'object' THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, 'parse_data_invalid'; RETURN;
    END IF;
    v_document_id := (v_job.document_ids)[1];

    INSERT INTO results (tenant_id, job_id, document_id, config_revision_id, sample_key, data, engine)
    VALUES (v_job.tenant_id, p_job_id, v_document_id, v_job.configuration_revision_id,
            'parse', p_parse_data, COALESCE(p_engine, '{}'::JSONB))
    ON CONFLICT (job_id, document_id) WHERE sample_key = 'parse'
    DO UPDATE SET data = EXCLUDED.data, engine = EXCLUDED.engine, updated_at = NOW()
    RETURNING id INTO v_result_id;

    UPDATE processing_jobs
    SET parse_result_id = v_result_id, stage = 'binding', progress = GREATEST(progress, 10), updated_at = NOW()
    WHERE job_id = p_job_id;
    RETURN QUERY SELECT 'bound', v_result_id, NULL::TEXT;
END;
$$;

-- 只解析了部分页的结果不算（ADR-0047 决定 3）。解析事实写在 data.engine（解析任务只写这里），
-- 抽取任务另在 engine 列留一份，两处都看。requested_page_numbers 要单独看：带页范围又有
-- 未解读图片的解析，reason 会被改写成 uninterpreted_visual_content。
-- 新→旧、同刻按 id 降序，与 ResultService.list_results 的读取顺序一致。
CREATE OR REPLACE FUNCTION latest_complete_parse_result(p_tenant_id UUID, p_document_id UUID)
RETURNS SETOF results
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
    SELECT r.* FROM results r
    WHERE r.tenant_id = p_tenant_id
      AND r.document_id = p_document_id
      AND r.sample_key = 'parse'
      AND NOT EXISTS (
          SELECT 1 FROM (VALUES (r.data->'engine'), (r.engine)) AS e(facts)
          WHERE e.facts->'source_routing'->>'mode' = 'fill'
             OR e.facts->'coverage'->>'reason' = 'page_ranges_requested'
             OR jsonb_typeof(e.facts->'coverage'->'requested_page_numbers') = 'array'
      )
    ORDER BY r.created_at DESC, r.id DESC
    LIMIT 1;
$$;

CREATE OR REPLACE FUNCTION bind_capability_parse_result(
    p_job_id UUID,
    p_worker_id TEXT,
    p_attempts INT
)
RETURNS TABLE (out_status TEXT, out_parse_result_id UUID, out_parse_data JSONB, out_reason TEXT)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_job processing_jobs%ROWTYPE;
    v_parse results%ROWTYPE;
BEGIN
    SELECT * INTO v_job FROM processing_jobs WHERE job_id = p_job_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'not_found', NULL::UUID, NULL::JSONB, 'job_unknown';
        RETURN;
    END IF;

    -- 认领校验先于一切读取：没有持有权，就不告知、不固定本 Job 的输入。
    IF v_job.status <> 'processing' THEN
        RETURN QUERY SELECT 'stale', NULL::UUID, NULL::JSONB, 'job_not_processing';
        RETURN;
    END IF;
    IF v_job.locked_by IS DISTINCT FROM p_worker_id
       OR v_job.attempts IS DISTINCT FROM p_attempts THEN
        RETURN QUERY SELECT 'stale_token', NULL::UUID, NULL::JSONB, 'claim_ownership_lost';
        RETURN;
    END IF;

    IF v_job.parse_result_id IS NOT NULL THEN
        -- 重试：只读绑定，不改绑。绑定的行必须仍在本 Job 的 tenant + document 范围内。
        SELECT * INTO v_parse FROM results
        WHERE id = v_job.parse_result_id
          AND sample_key = 'parse'
          AND tenant_id = v_job.tenant_id
          AND document_id = v_job.document_ids[1];
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'invalid', v_job.parse_result_id, NULL::JSONB, 'parse_binding_out_of_scope';
            RETURN;
        END IF;
        -- own_parse：这份解析是本 Job 自己做的（在本任务里解析后重试），结果里如实写 parse_source。
        RETURN QUERY SELECT 'bound', v_parse.id, v_parse.data,
            CASE WHEN v_parse.job_id = p_job_id THEN 'own_parse' ELSE 'existing_binding' END;
        RETURN;
    END IF;

    -- Classify / Split 消费恰好一个 Document 的 ParseResult。
    IF v_job.tenant_id IS NULL
       OR v_job.document_ids IS NULL
       OR cardinality(v_job.document_ids) <> 1 THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::JSONB, 'input_scope_invalid';
        RETURN;
    END IF;

    -- 首次执行：取这份文档最新的完整解析。取不到就不固定，留给之后的执行。
    SELECT * INTO v_parse FROM latest_complete_parse_result(v_job.tenant_id, v_job.document_ids[1]);
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'unavailable', NULL::UUID, NULL::JSONB, 'parse_result_missing';
        RETURN;
    END IF;

    UPDATE processing_jobs
    SET parse_result_id = v_parse.id, updated_at = NOW()
    WHERE job_id = p_job_id;
    RETURN QUERY SELECT 'bound', v_parse.id, v_parse.data, 'bound';
END;
$$;

CREATE OR REPLACE FUNCTION admit_review_request(
    p_tenant_id UUID,
    p_requester_id UUID,
    p_is_admin BOOLEAN,
    p_document_ids UUID[],
    p_spec JSONB,
    p_configuration_id UUID,
    p_configuration_revision_id UUID,
    p_idempotency_key TEXT,
    p_request_fingerprint TEXT,
    p_policy_version TEXT,
    p_max_active_jobs INT,
    p_platform_invocation_id UUID DEFAULT NULL
)
RETURNS TABLE (out_status TEXT, out_request_id UUID, out_job_id UUID, out_reason TEXT)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_request_id UUID;
    v_fingerprint TEXT;
    v_reused_from UUID;
    v_job_id UUID;
    v_active_count INT;
    v_total INT := COALESCE(cardinality(p_document_ids), 0);
BEGIN
    IF v_total = 0 THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID, 'document_missing';
        RETURN;
    END IF;
    IF v_total > 10 THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID, 'document_count_exceeded';
        RETURN;
    END IF;
    IF (SELECT count(DISTINCT x) FROM unnest(p_document_ids) AS x) <> v_total THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID, 'document_ids_duplicated';
        RETURN;
    END IF;
    IF p_spec IS NULL OR p_spec->>'capability' IS DISTINCT FROM 'review' THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID, 'execution_spec_invalid';
        RETURN;
    END IF;

    -- 租户受理锁：与其他受理、删除文档同一把
    PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'forbidden', NULL::UUID, NULL::UUID, 'tenant_unknown';
        RETURN;
    END IF;

    IF (SELECT count(*) FROM documents d
        WHERE d.id = ANY(p_document_ids)
          AND d.tenant_id = p_tenant_id
          AND (p_is_admin OR d.user_id = p_requester_id)) <> v_total THEN
        RETURN QUERY SELECT 'not_found', NULL::UUID, NULL::UUID, 'document_unavailable';
        RETURN;
    END IF;

    IF p_idempotency_key IS NOT NULL THEN
        UPDATE job_requests
        SET idempotency_key = NULL
        WHERE tenant_id = p_tenant_id
          AND requester_id = p_requester_id
          AND capability = 'review'
          AND idempotency_key = p_idempotency_key
          AND created_at < NOW() - INTERVAL '24 hours';

        SELECT jr.request_id, jr.request_fingerprint, jr.reused_from_request_id
        INTO v_request_id, v_fingerprint, v_reused_from
        FROM job_requests jr
        WHERE jr.tenant_id = p_tenant_id
          AND jr.requester_id = p_requester_id
          AND jr.capability = 'review'
          AND jr.idempotency_key = p_idempotency_key;
        IF FOUND THEN
            IF v_fingerprint IS DISTINCT FROM p_request_fingerprint THEN
                RETURN QUERY SELECT 'conflict', v_request_id, NULL::UUID,
                    'idempotency_key_reused_with_different_request';
                RETURN;
            END IF;
            v_request_id := COALESCE(v_reused_from, v_request_id);
            SELECT j.job_id INTO v_job_id FROM processing_jobs j WHERE j.request_id = v_request_id;
            RETURN QUERY SELECT 'reused', v_request_id, v_job_id, 'idempotent_replay';
            RETURN;
        END IF;
    END IF;

    -- 完全相同（含文档顺序）的在途请求复用。
    SELECT jr.request_id, j.job_id INTO v_request_id, v_job_id
    FROM job_requests jr
    JOIN processing_jobs j
      ON j.request_id = jr.request_id
     AND j.status IN ('queued', 'processing')
    WHERE jr.tenant_id = p_tenant_id
      AND jr.requester_id = p_requester_id
      AND jr.capability = 'review'
      AND jr.reused_from_request_id IS NULL
      AND jr.request_fingerprint = p_request_fingerprint
      AND jr.request_payload = p_spec
      AND j.document_ids = p_document_ids
    ORDER BY jr.created_at
    LIMIT 1;
    IF FOUND THEN
        -- 新 Key 命中活动复用：落一条别名受理记录，保证终态后重试仍可找回
        IF p_idempotency_key IS NOT NULL THEN
            INSERT INTO job_requests (
                tenant_id, requester_id, capability, idempotency_key,
                request_fingerprint, request_payload, policy_version, reused_from_request_id
            ) VALUES (
                p_tenant_id, p_requester_id, 'review', p_idempotency_key,
                p_request_fingerprint, p_spec, p_policy_version, v_request_id
            );
        END IF;
        RETURN QUERY SELECT 'reused', v_request_id, v_job_id, 'active_request_reused';
        RETURN;
    END IF;

    SELECT count(*) INTO v_active_count
    FROM processing_jobs
    WHERE tenant_id = p_tenant_id
      AND status IN ('queued', 'processing');
    IF v_active_count + 1 > p_max_active_jobs THEN
        RETURN QUERY SELECT 'limit_exceeded', NULL::UUID, NULL::UUID, 'max_active_jobs_per_tenant';
        RETURN;
    END IF;

    INSERT INTO job_requests (
        tenant_id, requester_id, capability, idempotency_key,
        request_fingerprint, request_payload, policy_version
    ) VALUES (
        p_tenant_id, p_requester_id, 'review', p_idempotency_key,
        p_request_fingerprint, p_spec, p_policy_version
    )
    RETURNING request_id INTO v_request_id;

    INSERT INTO processing_jobs (
        job_id, status, stage, progress, document_ids, error,
        created_by, tenant_id, configuration_id, configuration_revision_id,
        execution_spec, request_id, platform_invocation_id, created_at, updated_at
    ) VALUES (
        gen_random_uuid(), 'queued', 'queued', 0, p_document_ids, NULL,
        p_requester_id, p_tenant_id, p_configuration_id, p_configuration_revision_id,
        p_spec, v_request_id, p_platform_invocation_id, NOW(), NOW()
    )
    RETURNING job_id INTO v_job_id;

    RETURN QUERY SELECT 'ok', v_request_id, v_job_id, NULL::TEXT;
END;
$$;

CREATE OR REPLACE FUNCTION bind_review_parse_result(
    p_job_id UUID,
    p_worker_id TEXT,
    p_attempts INT,
    p_document_id UUID
)
RETURNS TABLE (out_status TEXT, out_parse_result_id UUID, out_parse_data JSONB, out_reason TEXT)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_job processing_jobs%ROWTYPE;
    v_parse results%ROWTYPE;
    v_bound UUID;
BEGIN
    SELECT * INTO v_job FROM processing_jobs WHERE job_id = p_job_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'not_found', NULL::UUID, NULL::JSONB, 'job_unknown';
        RETURN;
    END IF;

    -- 认领校验先于一切读取：没有持有权，就不告知、不固定本 Job 的输入。
    IF v_job.status <> 'processing' THEN
        RETURN QUERY SELECT 'stale', NULL::UUID, NULL::JSONB, 'job_not_processing';
        RETURN;
    END IF;
    IF v_job.locked_by IS DISTINCT FROM p_worker_id
       OR v_job.attempts IS DISTINCT FROM p_attempts THEN
        RETURN QUERY SELECT 'stale_token', NULL::UUID, NULL::JSONB, 'claim_ownership_lost';
        RETURN;
    END IF;
    IF v_job.tenant_id IS NULL
       OR p_document_id IS NULL
       OR NOT COALESCE(p_document_id = ANY(v_job.document_ids), FALSE) THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::JSONB, 'input_scope_invalid';
        RETURN;
    END IF;

    v_bound := (v_job.parse_bindings->>p_document_id::TEXT)::UUID;
    IF v_bound IS NOT NULL THEN
        -- 重试：只读绑定，不改绑。
        SELECT * INTO v_parse FROM results
        WHERE id = v_bound
          AND sample_key = 'parse'
          AND tenant_id = v_job.tenant_id
          AND document_id = p_document_id;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'invalid', v_bound, NULL::JSONB, 'parse_binding_out_of_scope';
            RETURN;
        END IF;
        RETURN QUERY SELECT 'bound', v_parse.id, v_parse.data,
            CASE WHEN v_parse.job_id = p_job_id THEN 'own_parse' ELSE 'existing_binding' END;
        RETURN;
    END IF;

    SELECT * INTO v_parse FROM latest_complete_parse_result(v_job.tenant_id, p_document_id);
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'unavailable', NULL::UUID, NULL::JSONB, 'parse_result_missing';
        RETURN;
    END IF;

    UPDATE processing_jobs
    SET parse_bindings = parse_bindings || jsonb_build_object(p_document_id::TEXT, v_parse.id),
        parse_result_id = CASE WHEN document_ids[1] = p_document_id THEN v_parse.id ELSE parse_result_id END,
        updated_at = NOW()
    WHERE job_id = p_job_id;
    RETURN QUERY SELECT 'bound', v_parse.id, v_parse.data, 'bound';
END;
$$;

CREATE OR REPLACE FUNCTION commit_review_parse_result(
    p_job_id UUID,
    p_worker_id TEXT,
    p_attempts INT,
    p_document_id UUID,
    p_parse_data JSONB,
    p_engine JSONB
)
RETURNS TABLE (out_status TEXT, out_parse_result_id UUID, out_reason TEXT)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_job processing_jobs%ROWTYPE;
    v_result_id UUID;
BEGIN
    SELECT * INTO v_job FROM processing_jobs WHERE job_id = p_job_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'not_found', NULL::UUID, 'job_unknown';
        RETURN;
    END IF;
    IF v_job.status <> 'processing'
       OR v_job.locked_by IS DISTINCT FROM p_worker_id
       OR v_job.attempts IS DISTINCT FROM p_attempts THEN
        RETURN QUERY SELECT 'stale_token', NULL::UUID, 'claim_ownership_lost';
        RETURN;
    END IF;
    IF v_job.tenant_id IS NULL
       OR p_document_id IS NULL
       OR NOT COALESCE(p_document_id = ANY(v_job.document_ids), FALSE) THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, 'input_scope_invalid';
        RETURN;
    END IF;
    -- 响应丢失后的重发：绑定已经写入，原样回答。
    IF v_job.parse_bindings ? p_document_id::TEXT THEN
        RETURN QUERY SELECT 'already_bound', (v_job.parse_bindings->>p_document_id::TEXT)::UUID, NULL::TEXT;
        RETURN;
    END IF;
    IF p_parse_data IS NULL OR jsonb_typeof(p_parse_data) <> 'object' THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, 'parse_data_invalid';
        RETURN;
    END IF;

    INSERT INTO results (tenant_id, job_id, document_id, config_revision_id, sample_key, data, engine)
    VALUES (v_job.tenant_id, p_job_id, p_document_id, v_job.configuration_revision_id,
            'parse', p_parse_data, COALESCE(p_engine, '{}'::JSONB))
    RETURNING id INTO v_result_id;

    UPDATE processing_jobs
    SET parse_bindings = parse_bindings || jsonb_build_object(p_document_id::TEXT, v_result_id),
        parse_result_id = CASE WHEN document_ids[1] = p_document_id THEN v_result_id ELSE parse_result_id END,
        updated_at = NOW()
    WHERE job_id = p_job_id;
    RETURN QUERY SELECT 'bound', v_result_id, NULL::TEXT;
END;
$$;

CREATE OR REPLACE FUNCTION commit_review_job(
    p_job_id UUID,
    p_worker_id TEXT,
    p_attempts INT,
    p_outcome TEXT,
    p_error TEXT,
    p_result_data JSONB,
    p_engine JSONB,
    p_parse_result_id UUID
)
RETURNS TABLE (out_status TEXT, out_reason TEXT)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_job processing_jobs%ROWTYPE;
BEGIN
    SELECT * INTO v_job FROM processing_jobs WHERE job_id = p_job_id FOR UPDATE;
    -- 只在本次认领仍有效的成功交卷上多查一步；其余情形由 commit_capability_job 回答。
    IF FOUND AND p_outcome = 'ok' AND v_job.status = 'processing'
       AND v_job.locked_by IS NOT DISTINCT FROM p_worker_id
       AND v_job.attempts IS NOT DISTINCT FROM p_attempts
       AND EXISTS (
           SELECT 1 FROM unnest(v_job.document_ids) AS d(id)
           WHERE NOT EXISTS (
               SELECT 1 FROM results r
               WHERE r.id = (v_job.parse_bindings->>d.id::TEXT)::UUID
                 AND r.sample_key = 'parse'
                 AND r.tenant_id = v_job.tenant_id
                 AND r.document_id = d.id
           )
       ) THEN
        RETURN QUERY SELECT 'invalid', 'parse_binding_missing';
        RETURN;
    END IF;
    RETURN QUERY SELECT * FROM commit_capability_job(
        p_job_id, p_worker_id, p_attempts, p_outcome, p_error, p_result_data, p_engine, p_parse_result_id);
END;
$$;

CREATE TABLE IF NOT EXISTS review_decisions (
    job_id UUID NOT NULL REFERENCES processing_jobs(job_id) ON DELETE CASCADE,
    check_no INT NOT NULL CHECK (check_no >= 0),
    tenant_id UUID NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pass', 'fail', 'not_applicable')),
    note TEXT CHECK (char_length(note) <= 2000),
    decided_by UUID NOT NULL,
    decided_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (job_id, check_no)
);
ALTER TABLE review_decisions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON review_decisions FROM anon, authenticated;
GRANT ALL ON review_decisions TO service_role;
DROP POLICY IF EXISTS "Service role full access to review_decisions" ON review_decisions;
CREATE POLICY "Service role full access to review_decisions" ON review_decisions
    FOR ALL USING (auth.role() = 'service_role') WITH CHECK (auth.role() = 'service_role');

-- 仅受信服务角色：这些函数是 SECURITY DEFINER，身份参数由调用方声明。
REVOKE ALL ON FUNCTION latest_complete_parse_result(UUID, UUID) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION latest_complete_parse_result(UUID, UUID) TO service_role;
REVOKE ALL ON FUNCTION admit_review_request(UUID, UUID, BOOLEAN, UUID[], JSONB, UUID, UUID, TEXT, TEXT, TEXT, INT, UUID) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION admit_review_request(UUID, UUID, BOOLEAN, UUID[], JSONB, UUID, UUID, TEXT, TEXT, TEXT, INT, UUID) TO service_role;
REVOKE ALL ON FUNCTION bind_review_parse_result(UUID, TEXT, INT, UUID) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION bind_review_parse_result(UUID, TEXT, INT, UUID) TO service_role;
REVOKE ALL ON FUNCTION commit_review_parse_result(UUID, TEXT, INT, UUID, JSONB, JSONB) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION commit_review_parse_result(UUID, TEXT, INT, UUID, JSONB, JSONB) TO service_role;
REVOKE ALL ON FUNCTION commit_review_job(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB, UUID) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION commit_review_job(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB, UUID) TO service_role;

SELECT pg_notify('pgrst', 'reload schema');
