-- 067: 比对（Compare）的受理
--
-- 比对与审核走同一条多文档路径：按文档绑定解析、写解析结果和交卷直接用 066 的
-- bind_review_parse_result / commit_review_parse_result / commit_review_job（里面没有审核专有的判断，
-- 名字沿用）。需要改的只有两处：
-- 1. job_requests.capability 放开到 compare；没有比对模板，configurations.type 不变。
-- 2. admit_review_request 受理所有多文档能力（review、compare），能力名取自 p_spec->>'capability'；
--    compare 恰好两份文档且不带配置。
--
-- 先迁移、后发布：旧库会拒绝 compare 的受理。

ALTER TABLE job_requests DROP CONSTRAINT IF EXISTS job_requests_capability_check;
ALTER TABLE job_requests ADD CONSTRAINT job_requests_capability_check
    CHECK (capability IN ('parse', 'classify', 'split', 'review', 'compare'));

COMMENT ON COLUMN processing_jobs.parse_bindings IS '多文档任务（审核、比对）按文档固定的解析结果：document_id -> results.id';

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
    v_capability TEXT := p_spec->>'capability';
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
    IF v_capability IS NULL OR v_capability NOT IN ('review', 'compare') THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID, 'execution_spec_invalid';
        RETURN;
    END IF;
    -- 比对是两份文档前后比，没有模板。
    IF v_capability = 'compare' AND v_total <> 2 THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID, 'document_count_invalid';
        RETURN;
    END IF;
    IF v_capability = 'compare'
       AND (p_configuration_id IS NOT NULL OR p_configuration_revision_id IS NOT NULL) THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID, 'configuration_not_allowed';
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
          AND capability = v_capability
          AND idempotency_key = p_idempotency_key
          AND created_at < NOW() - INTERVAL '24 hours';

        SELECT jr.request_id, jr.request_fingerprint, jr.reused_from_request_id
        INTO v_request_id, v_fingerprint, v_reused_from
        FROM job_requests jr
        WHERE jr.tenant_id = p_tenant_id
          AND jr.requester_id = p_requester_id
          AND jr.capability = v_capability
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
      AND jr.capability = v_capability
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
                p_tenant_id, p_requester_id, v_capability, p_idempotency_key,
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
        p_tenant_id, p_requester_id, v_capability, p_idempotency_key,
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

REVOKE ALL ON FUNCTION admit_review_request(UUID, UUID, BOOLEAN, UUID[], JSONB, UUID, UUID, TEXT, TEXT, TEXT, INT, UUID) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION admit_review_request(UUID, UUID, BOOLEAN, UUID[], JSONB, UUID, UUID, TEXT, TEXT, TEXT, INT, UUID) TO service_role;
COMMENT ON FUNCTION admit_review_request(UUID, UUID, BOOLEAN, UUID[], JSONB, UUID, UUID, TEXT, TEXT, TEXT, INT, UUID)
    IS '受理所有多文档能力（review、compare）的任务';

SELECT pg_notify('pgrst', 'reload schema');
