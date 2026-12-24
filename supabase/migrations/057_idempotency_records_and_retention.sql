-- 通用提交幂等记录。记录只保留 24 小时，过期后允许同一个键重新使用。
CREATE TABLE IF NOT EXISTS idempotency_records (
    owner               TEXT NOT NULL,
    operation           TEXT NOT NULL,
    idempotency_key     TEXT NOT NULL,
    fingerprint         TEXT NOT NULL,
    resource_id         TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (owner, operation, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_idempotency_records_created_at
    ON idempotency_records(created_at);

ALTER TABLE idempotency_records ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON idempotency_records FROM anon, authenticated;
GRANT ALL ON idempotency_records TO service_role;
DROP POLICY IF EXISTS "Service role full access to idempotency_records" ON idempotency_records;
CREATE POLICY "Service role full access to idempotency_records" ON idempotency_records
    FOR ALL USING (auth.role() = 'service_role') WITH CHECK (auth.role() = 'service_role');

-- PostgREST 写入前清理同作用域中过期的键，避免唯一约束永久占用。
CREATE OR REPLACE FUNCTION purge_expired_idempotency_record()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
    DELETE FROM idempotency_records
    WHERE owner = NEW.owner
      AND operation = NEW.operation
      AND idempotency_key = NEW.idempotency_key
      AND created_at < NOW() - INTERVAL '24 hours';
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_purge_expired_idempotency_record ON idempotency_records;
CREATE TRIGGER trg_purge_expired_idempotency_record
BEFORE INSERT ON idempotency_records
FOR EACH ROW EXECUTE FUNCTION purge_expired_idempotency_record();

-- 057 在受理函数内释放 Parse/Batch 的过期键，保持请求台账和 Job 归属。
DROP TRIGGER IF EXISTS trg_purge_expired_parse_request_idempotency ON job_requests;
DROP FUNCTION IF EXISTS purge_expired_parse_request_idempotency();

CREATE OR REPLACE FUNCTION admit_parse_request(
    p_tenant_id UUID,
    p_requester_id UUID,
    p_is_admin BOOLEAN,
    p_document_ids UUID[],
    p_spec JSONB,
    p_idempotency_key TEXT,
    p_request_fingerprint TEXT,
    p_policy_version TEXT,
    p_max_files INT,
    p_max_active_jobs INT,
    p_platform_invocation_id UUID DEFAULT NULL
)
RETURNS TABLE (
    out_status TEXT,
    out_request_id UUID,
    out_job_ids UUID[],
    out_reason TEXT
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_doc_total INT;
    v_doc_count INT;
    v_request_id UUID;
    v_source_request_id UUID;
    v_existing_fingerprint TEXT;
    v_existing_reused_from UUID;
    v_conflict RECORD;
    v_active_count INT;
    v_job_ids UUID[] := '{}';
    v_new_job_id UUID;
    v_doc_id UUID;
BEGIN
    -- 0. 纵深防御（API 层已完成格式校验）
    IF p_document_ids IS NULL OR cardinality(p_document_ids) = 0 THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID[], 'document_ids_empty';
        RETURN;
    END IF;
    v_doc_total := cardinality(p_document_ids);
    IF (SELECT count(DISTINCT x) FROM unnest(p_document_ids) AS x) <> v_doc_total THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID[], 'document_ids_duplicated';
        RETURN;
    END IF;
    IF v_doc_total > p_max_files THEN
        RETURN QUERY SELECT 'limit_exceeded', NULL::UUID, NULL::UUID[], 'max_files_per_request';
        RETURN;
    END IF;

    -- 1. 租户受理锁：串行化同租户的受理与删除
    PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'forbidden', NULL::UUID, NULL::UUID[], 'tenant_unknown';
        RETURN;
    END IF;

    -- 2. 文档存在性、租户归属与所有权
    SELECT count(*) INTO v_doc_count
    FROM documents d
    WHERE d.id = ANY(p_document_ids)
      AND d.tenant_id = p_tenant_id
      AND (p_is_admin OR d.user_id = p_requester_id);
    IF v_doc_count <> v_doc_total THEN
        RETURN QUERY SELECT 'not_found', NULL::UUID, NULL::UUID[], 'document_unavailable';
        RETURN;
    END IF;

    -- 3. 幂等键
    IF p_idempotency_key IS NOT NULL THEN
        UPDATE job_requests
        SET idempotency_key = NULL
        WHERE tenant_id = p_tenant_id
          AND requester_id = p_requester_id
          AND capability = 'parse'
          AND idempotency_key = p_idempotency_key
          AND created_at < NOW() - INTERVAL '24 hours';

        SELECT jr.request_id, jr.request_fingerprint, jr.reused_from_request_id
        INTO v_request_id, v_existing_fingerprint, v_existing_reused_from
        FROM job_requests jr
        WHERE jr.tenant_id = p_tenant_id
          AND jr.requester_id = p_requester_id
          AND jr.capability = 'parse'
          AND jr.idempotency_key = p_idempotency_key;
        IF FOUND THEN
            IF v_existing_fingerprint = p_request_fingerprint THEN
                -- 别名行解析到其来源请求的 Job
                v_source_request_id := COALESCE(v_existing_reused_from, v_request_id);
                SELECT COALESCE(array_agg(j.job_id ORDER BY j.created_at, j.job_id), '{}')
                INTO v_job_ids
                FROM processing_jobs j
                WHERE j.request_id = v_source_request_id;
                RETURN QUERY SELECT 'reused', v_source_request_id, v_job_ids, 'idempotent_replay';
                RETURN;
            END IF;
            RETURN QUERY SELECT 'conflict', v_request_id, NULL::UUID[],
                'idempotency_key_reused_with_different_request';
            RETURN;
        END IF;
    END IF;

    -- 4. 活动请求冲突：文档集合有交集时，只有完全一致（发起人+指纹+集合）才复用
    FOR v_conflict IN
        SELECT jr.request_id, jr.request_fingerprint, jr.requester_id, jr.request_payload,
               array_agg(DISTINCT d.doc_id) AS doc_set
        FROM job_requests jr
        JOIN processing_jobs j
          ON j.request_id = jr.request_id
         AND j.status IN ('queued', 'processing')
        CROSS JOIN LATERAL unnest(j.document_ids) AS d(doc_id)
        WHERE jr.tenant_id = p_tenant_id
          AND jr.reused_from_request_id IS NULL
        GROUP BY jr.request_id, jr.request_fingerprint, jr.requester_id, jr.request_payload
        HAVING array_agg(DISTINCT d.doc_id) && p_document_ids
    LOOP
        IF v_conflict.doc_set @> p_document_ids
           AND v_conflict.doc_set <@ p_document_ids
           AND v_conflict.requester_id = p_requester_id
           AND v_conflict.request_fingerprint = p_request_fingerprint
           -- 执行等价：冻结规格完全一致（含策略版本与有效参数）
           AND v_conflict.request_payload = COALESCE(p_spec, '{}'::jsonb) THEN
            -- 新 Key 命中活动复用：落一条别名受理记录，保证终态后重试仍可找回
            IF p_idempotency_key IS NOT NULL THEN
                INSERT INTO job_requests (
                    tenant_id, requester_id, capability, idempotency_key,
                    request_fingerprint, request_payload, policy_version,
                    reused_from_request_id
                ) VALUES (
                    p_tenant_id, p_requester_id, 'parse', p_idempotency_key,
                    p_request_fingerprint, COALESCE(p_spec, '{}'::jsonb), p_policy_version,
                    v_conflict.request_id
                );
            END IF;
            SELECT COALESCE(array_agg(j.job_id ORDER BY j.created_at, j.job_id), '{}')
            INTO v_job_ids
            FROM processing_jobs j
            WHERE j.request_id = v_conflict.request_id;
            RETURN QUERY SELECT 'reused', v_conflict.request_id, v_job_ids, 'active_request_reused';
            RETURN;
        END IF;
        RETURN QUERY SELECT 'conflict', v_conflict.request_id, NULL::UUID[],
            'input_overlaps_active_request';
        RETURN;
    END LOOP;

    -- 5. 活动 Job 上限
    SELECT count(*) INTO v_active_count
    FROM processing_jobs
    WHERE tenant_id = p_tenant_id
      AND status IN ('queued', 'processing');
    IF v_active_count + v_doc_total > p_max_active_jobs THEN
        RETURN QUERY SELECT 'limit_exceeded', NULL::UUID, NULL::UUID[], 'max_active_jobs_per_tenant';
        RETURN;
    END IF;

    -- 6. 创建请求记录 + 每文件一个 Job
    INSERT INTO job_requests (
        tenant_id, requester_id, capability, idempotency_key,
        request_fingerprint, request_payload, policy_version
    ) VALUES (
        p_tenant_id, p_requester_id, 'parse', p_idempotency_key,
        p_request_fingerprint, COALESCE(p_spec, '{}'::jsonb), p_policy_version
    )
    RETURNING request_id INTO v_request_id;

    FOREACH v_doc_id IN ARRAY p_document_ids LOOP
        INSERT INTO processing_jobs (
            job_id, status, stage, progress, document_ids, error,
            created_by, tenant_id, execution_spec, request_id,
            platform_invocation_id, created_at, updated_at
        ) VALUES (
            gen_random_uuid(), 'queued', 'queued', 0, ARRAY[v_doc_id], NULL,
            p_requester_id, p_tenant_id,
            COALESCE(p_spec, '{}'::jsonb) || jsonb_build_object('document_id', v_doc_id),
            v_request_id,
            p_platform_invocation_id, NOW(), NOW()
        )
        RETURNING job_id INTO v_new_job_id;
        v_job_ids := array_append(v_job_ids, v_new_job_id);
    END LOOP;

    RETURN QUERY SELECT 'ok', v_request_id, v_job_ids, NULL::TEXT;
END;
$$;
