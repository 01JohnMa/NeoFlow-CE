-- 064: Classify / Split 的受理、输入与用量（ADR-0047）
--
-- 1. job_requests.capability 放开到 classify / split。
-- 2. 新增 admit_sorting_request：一次提交一个文档、一个 Job。
-- 3. bind_capability_parse_result（取自 063）：首次绑定跳过只解析了部分页的结果；
--    绑定是本 Job 自己解析的结果时回 own_parse。
-- 4. 新增 commit_capability_parse_result：在分类/拆分任务里解析时，写入并绑定。不复用
--    commit_extract_parse_result：045 给它包了一层抽取质量快照，会把解析内容写进
--    不可更新、不可删除的 quality_parse_artifacts。
-- 5. commit_capability_job（取自 063）：完成与失败都写 processing_jobs.usage。
-- 6. admit_extract_request（取自 060）：同内容在途冲突只看抽取任务。
--
-- 先迁移、后发布：新代码调用本迁移新增的两个函数。

ALTER TABLE job_requests DROP CONSTRAINT IF EXISTS job_requests_capability_check;
ALTER TABLE job_requests ADD CONSTRAINT job_requests_capability_check
    CHECK (capability IN ('parse', 'classify', 'split'));

CREATE OR REPLACE FUNCTION admit_sorting_request(
    p_capability TEXT,
    p_tenant_id UUID,
    p_requester_id UUID,
    p_is_admin BOOLEAN,
    p_document_id UUID,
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
BEGIN
    IF p_capability IS NULL OR p_capability NOT IN ('classify', 'split') THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID, 'capability_invalid';
        RETURN;
    END IF;
    IF p_document_id IS NULL THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID, 'document_missing';
        RETURN;
    END IF;
    IF p_spec IS NULL OR p_spec->>'capability' IS DISTINCT FROM p_capability THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID, 'execution_spec_invalid';
        RETURN;
    END IF;

    -- 租户受理锁：与 parse / extract 受理、删除文档同一把
    PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'forbidden', NULL::UUID, NULL::UUID, 'tenant_unknown';
        RETURN;
    END IF;

    PERFORM 1 FROM documents d
    WHERE d.id = p_document_id
      AND d.tenant_id = p_tenant_id
      AND (p_is_admin OR d.user_id = p_requester_id);
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'not_found', NULL::UUID, NULL::UUID, 'document_unavailable';
        RETURN;
    END IF;

    IF p_idempotency_key IS NOT NULL THEN
        UPDATE job_requests
        SET idempotency_key = NULL
        WHERE tenant_id = p_tenant_id
          AND requester_id = p_requester_id
          AND capability = p_capability
          AND idempotency_key = p_idempotency_key
          AND created_at < NOW() - INTERVAL '24 hours';

        SELECT jr.request_id, jr.request_fingerprint, jr.reused_from_request_id
        INTO v_request_id, v_fingerprint, v_reused_from
        FROM job_requests jr
        WHERE jr.tenant_id = p_tenant_id
          AND jr.requester_id = p_requester_id
          AND jr.capability = p_capability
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

    -- 完全相同的在途请求复用；同一文档上的另一套规则是另一个任务，不算冲突。
    SELECT jr.request_id, j.job_id INTO v_request_id, v_job_id
    FROM job_requests jr
    JOIN processing_jobs j
      ON j.request_id = jr.request_id
     AND j.status IN ('queued', 'processing')
    WHERE jr.tenant_id = p_tenant_id
      AND jr.requester_id = p_requester_id
      AND jr.capability = p_capability
      AND jr.reused_from_request_id IS NULL
      AND jr.request_fingerprint = p_request_fingerprint
      AND jr.request_payload = p_spec
      AND j.document_ids = ARRAY[p_document_id]
    ORDER BY jr.created_at
    LIMIT 1;
    IF FOUND THEN
        -- 新 Key 命中活动复用：落一条别名受理记录，保证终态后重试仍可找回
        IF p_idempotency_key IS NOT NULL THEN
            INSERT INTO job_requests (
                tenant_id, requester_id, capability, idempotency_key,
                request_fingerprint, request_payload, policy_version, reused_from_request_id
            ) VALUES (
                p_tenant_id, p_requester_id, p_capability, p_idempotency_key,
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
        p_tenant_id, p_requester_id, p_capability, p_idempotency_key,
        p_request_fingerprint, p_spec, p_policy_version
    )
    RETURNING request_id INTO v_request_id;

    INSERT INTO processing_jobs (
        job_id, status, stage, progress, document_ids, error,
        created_by, tenant_id, configuration_id, configuration_revision_id,
        execution_spec, request_id, platform_invocation_id, created_at, updated_at
    ) VALUES (
        gen_random_uuid(), 'queued', 'queued', 0, ARRAY[p_document_id], NULL,
        p_requester_id, p_tenant_id, p_configuration_id, p_configuration_revision_id,
        p_spec || jsonb_build_object('document_id', p_document_id),
        v_request_id, p_platform_invocation_id, NOW(), NOW()
    )
    RETURNING job_id INTO v_job_id;

    RETURN QUERY SELECT 'ok', v_request_id, v_job_id, NULL::TEXT;
END;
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

    -- 首次执行：按 tenant + document 取最新的 ParseResult（新→旧，同刻按 id 降序，
    -- 与 ResultService.list_results 的读取顺序一致）。取不到就不固定，留给之后的执行。
    -- 只解析了部分页的结果不算（ADR-0047 决定 3）。解析事实写在 data.engine（解析任务只写这里），
    -- 抽取任务另在 engine 列留一份，两处都看。requested_page_numbers 要单独看：带页范围又有
    -- 未解读图片的解析，reason 会被改写成 uninterpreted_visual_content。
    SELECT r.* INTO v_parse FROM results r
    WHERE r.tenant_id = v_job.tenant_id
      AND r.document_id = v_job.document_ids[1]
      AND r.sample_key = 'parse'
      AND NOT EXISTS (
          SELECT 1 FROM (VALUES (r.data->'engine'), (r.engine)) AS e(facts)
          WHERE e.facts->'source_routing'->>'mode' = 'fill'
             OR e.facts->'coverage'->>'reason' = 'page_ranges_requested'
             OR jsonb_typeof(e.facts->'coverage'->'requested_page_numbers') = 'array'
      )
    ORDER BY r.created_at DESC, r.id DESC
    LIMIT 1;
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

CREATE OR REPLACE FUNCTION commit_capability_parse_result(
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
    -- 响应丢失后的重发：绑定已经写入，原样回答。
    IF v_job.parse_result_id IS NOT NULL THEN
        RETURN QUERY SELECT 'already_bound', v_job.parse_result_id, NULL::TEXT;
        RETURN;
    END IF;
    IF v_job.tenant_id IS NULL
       OR v_job.document_ids IS NULL
       OR cardinality(v_job.document_ids) <> 1 THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, 'input_scope_invalid';
        RETURN;
    END IF;
    IF p_parse_data IS NULL OR jsonb_typeof(p_parse_data) <> 'object' THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, 'parse_data_invalid';
        RETURN;
    END IF;

    INSERT INTO results (tenant_id, job_id, document_id, config_revision_id, sample_key, data, engine)
    VALUES (v_job.tenant_id, p_job_id, v_job.document_ids[1], v_job.configuration_revision_id,
            'parse', p_parse_data, COALESCE(p_engine, '{}'::JSONB))
    RETURNING id INTO v_result_id;

    UPDATE processing_jobs
    SET parse_result_id = v_result_id, updated_at = NOW()
    WHERE job_id = p_job_id;
    RETURN QUERY SELECT 'bound', v_result_id, NULL::TEXT;
END;
$$;

CREATE OR REPLACE FUNCTION commit_capability_job(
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
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'not_found', 'job_unknown';
        RETURN;
    END IF;

    -- 重放：已完成且产物在。无论令牌是否仍有效都如实回答，调用方据此回读，不重做也不改标失败。
    IF v_job.status = 'completed' AND p_outcome = 'ok'
       AND EXISTS (SELECT 1 FROM results WHERE job_id = p_job_id AND sample_key = 'default') THEN
        RETURN QUERY SELECT 'already_committed', 'existing_artifact';
        RETURN;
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
        IF p_result_data IS NULL OR jsonb_typeof(p_result_data) NOT IN ('object', 'array') THEN
            RETURN QUERY SELECT 'invalid', 'result_data_invalid';
            RETURN;
        END IF;

        -- 输入绑定：成功交卷只接受与 Job 上固定的绑定一致、且仍在本租户本文档范围内的 ParseResult。
        IF v_job.parse_result_id IS NULL THEN
            RETURN QUERY SELECT 'invalid', 'parse_binding_missing';
            RETURN;
        END IF;
        IF p_parse_result_id IS DISTINCT FROM v_job.parse_result_id THEN
            RETURN QUERY SELECT 'invalid', 'parse_binding_mismatch';
            RETURN;
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM results r
            WHERE r.id = v_job.parse_result_id
              AND r.sample_key = 'parse'
              AND r.tenant_id = v_job.tenant_id
              AND r.document_id = v_job.document_ids[1]
        ) THEN
            RETURN QUERY SELECT 'invalid', 'parse_binding_out_of_scope';
            RETURN;
        END IF;

        INSERT INTO results (
            tenant_id, job_id, document_id, config_revision_id,
            sample_key, data, engine
        ) VALUES (
            v_job.tenant_id, p_job_id, v_job.document_ids[1], v_job.configuration_revision_id,
            'default', p_result_data, p_engine
        );
        UPDATE processing_jobs
        SET status = 'completed', stage = 'completed', progress = 100,
            error = NULL, finished_at = NOW(), updated_at = NOW(),
            locked_by = NULL, locked_at = NULL,
            usage = normalize_processing_usage(COALESCE(p_engine->'usage', '{}'::JSONB))
        WHERE job_id = p_job_id;
        RETURN QUERY SELECT 'completed', NULL::TEXT;
        RETURN;
    END IF;

    -- 失败交卷：同样受上面的认领校验约束，失效的执行者连失败也写不进去。
    UPDATE processing_jobs
    SET status = 'failed', stage = 'failed', progress = -1,
        error = p_error, finished_at = NOW(), updated_at = NOW(),
        locked_by = NULL, locked_at = NULL,
        usage = normalize_processing_usage(COALESCE(p_engine->'usage', '{}'::JSONB))
    WHERE job_id = p_job_id;
    RETURN QUERY SELECT 'failed', NULL::TEXT;
END;
$$;

CREATE OR REPLACE FUNCTION admit_extract_request(
    p_tenant_id UUID,
    p_requester_id UUID,
    p_is_admin BOOLEAN,
    p_document_id UUID,
    p_execution_spec JSONB,
    p_configuration_id UUID DEFAULT NULL,
    p_configuration_revision_id UUID DEFAULT NULL,
    p_platform_invocation_id UUID DEFAULT NULL,
    p_dedup_content_hash BOOLEAN DEFAULT TRUE,
    p_idempotency_owner TEXT DEFAULT NULL,
    p_idempotency_key TEXT DEFAULT NULL,
    p_request_fingerprint TEXT DEFAULT NULL,
    p_idempotency_reserved BOOLEAN DEFAULT FALSE,
    p_max_active_jobs INT DEFAULT NULL
)
RETURNS TABLE (
    out_status TEXT,
    out_job_id UUID,
    out_document_id UUID,
    out_reason TEXT
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    -- 公共 v1 抽取提交的幂等操作名；路由的 claim / complete / release 写的是同一批记录
    c_operation CONSTANT TEXT := 'extract-jobs';
    -- 与 057 相同的保留期：过期后同一个键可以重新使用
    c_retention CONSTANT INTERVAL := INTERVAL '24 hours';
    v_content_hash TEXT;
    v_dedup BOOLEAN := COALESCE(p_dedup_content_hash, TRUE);
    v_job_id UUID := gen_random_uuid();
    v_document_id UUID;
    v_record_fingerprint TEXT;
    v_record_resource TEXT;
    v_attempts INT := 0;
    v_active_count INT;
    -- 这次调用是否已经为幂等键写下新记录/绑定了调用方的占位记录；
    -- 后面的在途冲突与上限检查若拒绝，必须把这一写入撤销，否则键会指向不存在的 Job。
    v_idempotency_inserted BOOLEAN := FALSE;
    v_idempotency_bound_reservation BOOLEAN := FALSE;
BEGIN
    -- 0. 纵深防御（API 层已完成格式校验）
    IF p_document_id IS NULL THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID, 'document_missing';
        RETURN;
    END IF;
    -- 没有执行规格的 Extract Job 认领后也无法执行，不能入库
    IF p_execution_spec IS NULL OR jsonb_typeof(p_execution_spec) <> 'object' THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID, 'execution_spec_invalid';
        RETURN;
    END IF;
    -- 带了幂等键却缺 owner 或指纹：宁可拒绝，也不悄悄按"无幂等键"受理（那样重放会多建 Job）
    IF p_idempotency_key IS NOT NULL
       AND (p_idempotency_owner IS NULL OR p_request_fingerprint IS NULL) THEN
        RETURN QUERY SELECT 'invalid', NULL::UUID, NULL::UUID, 'idempotency_incomplete';
        RETURN;
    END IF;

    -- 1. 租户受理锁：串行化同租户的受理与删除。READ COMMITTED 下每条语句各取快照，
    --    等到锁之后的检查看到的，是前一个受理已经提交的 Job。
    PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'forbidden', NULL::UUID, NULL::UUID, 'tenant_unknown';
        RETURN;
    END IF;

    -- 2. 文档存在性、租户归属与所有权
    SELECT d.content_hash INTO v_content_hash
    FROM documents d
    WHERE d.id = p_document_id
      AND d.tenant_id = p_tenant_id
      AND (p_is_admin OR d.user_id = p_requester_id);
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'not_found', NULL::UUID, NULL::UUID, 'document_unavailable';
        RETURN;
    END IF;

    -- 3. 幂等键（先于在途冲突：同键重放要拿回原任务，而不是被原任务挡成 409）
    IF p_idempotency_key IS NOT NULL THEN
        -- 过期的键可重新使用，范围与 057 的清理触发器一致（同 owner / operation / key）
        DELETE FROM idempotency_records
        WHERE owner = p_idempotency_owner
          AND operation = c_operation
          AND idempotency_key = p_idempotency_key
          AND created_at < NOW() - c_retention;

        -- 记录可能在本事务读到它之后被别的请求改写（同一 owner 跨租户时不由租户锁串行化），
        -- 所以按"读—裁决—写"循环，直到本次受理对这条记录有确定的结果。
        LOOP
            v_attempts := v_attempts + 1;
            IF v_attempts > 10 THEN
                RAISE EXCEPTION 'admit_extract_request: 幂等键 % 的记录持续被改写', p_idempotency_key
                    USING ERRCODE = '40001';
            END IF;

            SELECT r.fingerprint, r.resource_id
            INTO v_record_fingerprint, v_record_resource
            FROM idempotency_records r
            WHERE r.owner = p_idempotency_owner
              AND r.operation = c_operation
              AND r.idempotency_key = p_idempotency_key;

            IF NOT FOUND THEN
                -- 键空闲：记录与新 Job 同事务写入，写入即绑定，不留"已占键、未绑定"的中间状态
                INSERT INTO idempotency_records (
                    owner, operation, idempotency_key, fingerprint, resource_id
                ) VALUES (
                    p_idempotency_owner, c_operation, p_idempotency_key,
                    p_request_fingerprint, v_job_id::TEXT
                )
                ON CONFLICT (owner, operation, idempotency_key) DO NOTHING;
                IF FOUND THEN
                    v_idempotency_inserted := TRUE;
                    EXIT;
                END IF;
                -- 键刚被别的请求占下：下一轮按那条记录裁决
                CONTINUE;
            END IF;

            IF v_record_fingerprint IS DISTINCT FROM p_request_fingerprint THEN
                RETURN QUERY SELECT 'conflict', NULL::UUID, NULL::UUID,
                    'idempotency_key_reused_with_different_request';
                RETURN;
            END IF;

            IF v_record_resource IS NULL THEN
                -- 同指纹、尚未绑定：调用方预留的占位记录由本次受理绑定；
                -- 不是调用方预留的，就是别的请求正在受理
                IF NOT COALESCE(p_idempotency_reserved, FALSE) THEN
                    RETURN QUERY SELECT 'in_use', NULL::UUID, NULL::UUID, 'idempotency_key_in_use';
                    RETURN;
                END IF;
                UPDATE idempotency_records
                SET resource_id = v_job_id::TEXT
                WHERE owner = p_idempotency_owner
                  AND operation = c_operation
                  AND idempotency_key = p_idempotency_key
                  AND resource_id IS NULL;
                IF FOUND THEN
                    v_idempotency_bound_reservation := TRUE;
                    EXIT;
                END IF;
                -- 占位记录刚被绑定或删除：下一轮按它的最新状态裁决
                CONTINUE;
            END IF;

            -- 已绑定：同指纹重放返回同一资源
            IF v_record_resource !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
                RETURN QUERY SELECT 'conflict', NULL::UUID, NULL::UUID,
                    'idempotency_key_reused_with_different_request';
                RETURN;
            END IF;
            -- owner 可以跨租户（平台 caller_id）：记录指向的必须是本租户的 Job，
            -- 否则对本次请求而言它是另一个请求，也不把别的租户的 Job 交出去
            SELECT j.document_ids[1] INTO v_document_id
            FROM processing_jobs j
            WHERE j.job_id = v_record_resource::UUID
              AND j.tenant_id = p_tenant_id;
            IF NOT FOUND THEN
                RETURN QUERY SELECT 'conflict', NULL::UUID, NULL::UUID,
                    'idempotency_key_reused_with_different_request';
                RETURN;
            END IF;
            RETURN QUERY SELECT 'reused', v_record_resource::UUID, v_document_id, 'idempotent_replay';
            RETURN;
        END LOOP;
    END IF;

    -- 4. 同内容在途冲突（ADR-0013）：同租户已有未终态的抽取任务落在这份内容上。
    --    规则与上传前的预检（has_in_flight_job_for_documents）一致：
    --    解析、分类、拆分任务在途不算重复抽取；终态之后可以重交；
    --    多文件拼装的提交由调用方关掉这项检查（拼装产物的哈希不作为去重依据）。
    IF v_dedup AND v_content_hash IS NOT NULL THEN
        IF EXISTS (
            SELECT 1
            FROM documents d
            JOIN processing_jobs j
              ON j.tenant_id = p_tenant_id
             AND j.status IN ('queued', 'processing')
             AND d.id = ANY(j.document_ids)
            WHERE d.tenant_id = p_tenant_id
              AND d.content_hash = v_content_hash
              AND (j.execution_spec IS NULL OR j.execution_spec->>'capability' = 'extract')
        ) THEN
            -- 受理没有成立：撤销第 3 步为本次请求占下的幂等键。
            -- 新记录直接删除；调用方预留的占位记录恢复 resource_id IS NULL。
            -- 不撤销的话，同 key 重试会拿到不存在的 Job，或被判成“同键不同请求”。
            IF v_idempotency_inserted THEN
                DELETE FROM idempotency_records
                WHERE owner = p_idempotency_owner
                  AND operation = c_operation
                  AND idempotency_key = p_idempotency_key
                  AND resource_id = v_job_id::TEXT;
            ELSIF v_idempotency_bound_reservation THEN
                UPDATE idempotency_records
                SET resource_id = NULL
                WHERE owner = p_idempotency_owner
                  AND operation = c_operation
                  AND idempotency_key = p_idempotency_key
                  AND resource_id = v_job_id::TEXT;
            END IF;
            RETURN QUERY SELECT 'conflict', NULL::UUID, NULL::UUID, 'document_in_active_job';
            RETURN;
        END IF;
    END IF;

    -- 5. 活动 Job 上限（只在调用方给了上限时检查）
    IF p_max_active_jobs IS NOT NULL THEN
        SELECT count(*) INTO v_active_count
        FROM processing_jobs
        WHERE tenant_id = p_tenant_id
          AND status IN ('queued', 'processing');
        IF v_active_count + 1 > p_max_active_jobs THEN
            -- 受理没有成立：撤销第 3 步为本次请求占下的幂等键。
            -- 新记录直接删除；调用方预留的占位记录恢复 resource_id IS NULL。
            -- 不撤销的话，同 key 重试会拿到不存在的 Job，或被判成“同键不同请求”。
            IF v_idempotency_inserted THEN
                DELETE FROM idempotency_records
                WHERE owner = p_idempotency_owner
                  AND operation = c_operation
                  AND idempotency_key = p_idempotency_key
                  AND resource_id = v_job_id::TEXT;
            ELSIF v_idempotency_bound_reservation THEN
                UPDATE idempotency_records
                SET resource_id = NULL
                WHERE owner = p_idempotency_owner
                  AND operation = c_operation
                  AND idempotency_key = p_idempotency_key
                  AND resource_id = v_job_id::TEXT;
            END IF;
            RETURN QUERY SELECT 'limit_exceeded', NULL::UUID, NULL::UUID, 'max_active_jobs_per_tenant';
            RETURN;
        END IF;
    END IF;

    -- 6. Job 入库。列集与 Job Ledger 的 create_job 一致；幂等记录已在第 3 步写入，
    --    与这里同属一个事务：Job 建不成，记录也一起回滚。
    INSERT INTO processing_jobs (
        job_id, status, stage, progress, document_ids, error,
        created_by, tenant_id, configuration_id, configuration_revision_id,
        execution_spec, platform_invocation_id, created_at, updated_at
    ) VALUES (
        v_job_id, 'queued', 'queued', 0, ARRAY[p_document_id], NULL,
        p_requester_id, p_tenant_id, p_configuration_id, p_configuration_revision_id,
        p_execution_spec, p_platform_invocation_id, NOW(), NOW()
    );

    RETURN QUERY SELECT 'ok', v_job_id, p_document_id, NULL::TEXT;
END;
$$;

-- 仅受信服务角色：这些函数是 SECURITY DEFINER，身份参数由调用方声明。
REVOKE ALL ON FUNCTION admit_sorting_request(TEXT, UUID, UUID, BOOLEAN, UUID, JSONB, UUID, UUID, TEXT, TEXT, TEXT, INT, UUID) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION admit_sorting_request(TEXT, UUID, UUID, BOOLEAN, UUID, JSONB, UUID, UUID, TEXT, TEXT, TEXT, INT, UUID) TO service_role;
REVOKE ALL ON FUNCTION bind_capability_parse_result(UUID, TEXT, INT) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION bind_capability_parse_result(UUID, TEXT, INT) TO service_role;
REVOKE ALL ON FUNCTION commit_capability_parse_result(UUID, TEXT, INT, JSONB, JSONB) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION commit_capability_parse_result(UUID, TEXT, INT, JSONB, JSONB) TO service_role;
REVOKE ALL ON FUNCTION commit_capability_job(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB, UUID) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION commit_capability_job(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB, UUID) TO service_role;
REVOKE ALL ON FUNCTION admit_extract_request(
    UUID, UUID, BOOLEAN, UUID, JSONB, UUID, UUID, UUID, BOOLEAN, TEXT, TEXT, TEXT, BOOLEAN, INT
) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION admit_extract_request(
    UUID, UUID, BOOLEAN, UUID, JSONB, UUID, UUID, UUID, BOOLEAN, TEXT, TEXT, TEXT, BOOLEAN, INT
) TO service_role;

SELECT pg_notify('pgrst', 'reload schema');
