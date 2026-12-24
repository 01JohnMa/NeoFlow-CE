-- 060: Extract 事务受理（admit_extract_request）
--
-- 背景：直连 Extract 的受理原本是"先查后写"：上传前按内容哈希查同租户的在途任务，
-- 再上传文档，再建 Job，三步不在一个事务里。并发提交同一份文件时，两个请求可以
-- 同时通过检查、各建一个 Job。Parse 早已由 admit_parse_request 在一个事务内受理；
-- 本迁移给 Extract 补上同构的命令。
--
-- admit_extract_request 在租户受理锁内（与 admit_parse_request、delete_document_guarded
-- 同一把锁）一次完成：
--   1. 文档存在、属于本租户、归发起人所有（或发起人是租户管理员）；
--   2. 幂等键：沿用 057 的 idempotency_records（owner TEXT / operation / idempotency_key /
--      fingerprint / resource_id），owner 与 fingerprint 的含义不变。不迁到 job_requests：
--      它以 requester_id（UUID）归属，装不下 owner（平台调用是 caller_id，用户调用是
--      "租户:用户"）；公共 v1 路由的 claim / complete / release 继续读写同一批记录；
--   3. 同内容在途冲突（ADR-0013）：同租户、同内容、未终态的非解析任务；
--   4. 活动 Job 上限：调用方传了上限才检查（目前没有 Extract 的上限配置，缺省不限）；
--   5. Job 入库，幂等记录与新 Job 在同一事务里绑定。
--
-- 返回 out_status：ok / reused / in_use / conflict / limit_exceeded / invalid /
-- not_found / forbidden，与 admit_parse_request 同一套取值（in_use 仅幂等键会有）。
--
-- 兼容：纯新增一个函数。不改表、不回填数据，不动 admit_parse_request 与 job_requests。
-- 调用方（api/routes/extract.py）在迁移之后才切换到这个 RPC；旧代码不认识它，也不受影响。
-- 新代码先于迁移上线时，RPC 调用会报"函数不存在"，直连抽取全部 500——所以必须先迁移、后发布。
-- 自建库（supabase/baseline）不会自动获得本函数，仍按迁移链应用。
--
-- 回滚：DROP FUNCTION admit_extract_request(UUID, UUID, BOOLEAN, UUID, JSONB, UUID, UUID,
-- UUID, BOOLEAN, TEXT, TEXT, TEXT, BOOLEAN, INT)，并回退调用方。函数只写 processing_jobs
-- 与 idempotency_records 两张既有表，每次调用要么整笔提交、要么什么也不留，没有中间状态要清理。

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

    -- 4. 同内容在途冲突（ADR-0013）：同租户已有未终态的非解析任务落在这份内容上。
    --    规则与上传前的预检（has_in_flight_job_for_documents）一致：
    --    解析任务（含 read_document）在途不算重复抽取；终态之后可以重交；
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
              AND (j.execution_spec IS NULL OR j.execution_spec->>'capability' <> 'parse')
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

COMMENT ON FUNCTION admit_extract_request(
    UUID, UUID, BOOLEAN, UUID, JSONB, UUID, UUID, UUID, BOOLEAN, TEXT, TEXT, TEXT, BOOLEAN, INT
) IS '受理一次 Extract 提交：租户锁内完成文档权限、幂等键、同内容在途冲突、活动 Job 上限检查，'
    '并创建 Job；幂等记录沿用 057 的 idempotency_records（operation=extract-jobs），与新 Job 同事务绑定。'
    'p_dedup_content_hash=FALSE 时跳过同内容在途冲突（多文件拼装提交）；'
    'p_idempotency_reserved=TRUE 表示调用方已为该键写入占位记录，由本次受理绑定；'
    'p_max_active_jobs 为空时不检查活动 Job 上限';

-- 函数执行权限：仅受信服务角色。库的默认权限会把新函数的 EXECUTE 发给 anon / authenticated，
-- 而本函数是 SECURITY DEFINER 且 p_is_admin 由调用方声明——不显式收回，匿名调用就能在任意租户建 Job。
REVOKE ALL ON FUNCTION admit_extract_request(
    UUID, UUID, BOOLEAN, UUID, JSONB, UUID, UUID, UUID, BOOLEAN, TEXT, TEXT, TEXT, BOOLEAN, INT
) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION admit_extract_request(
    UUID, UUID, BOOLEAN, UUID, JSONB, UUID, UUID, UUID, BOOLEAN, TEXT, TEXT, TEXT, BOOLEAN, INT
) TO service_role;

SELECT pg_notify('pgrst', 'reload schema');
