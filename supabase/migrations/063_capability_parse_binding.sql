-- 063: Classify/Split 的输入绑定与绑定感知交卷。
--
-- 规则（改的是机制，不是某一份文档）：
-- 1. 首次执行按 (tenant_id, document_ids[1]) 固定一份 ParseResult 到 processing_jobs.parse_result_id；
--    之后的执行（重试、响应丢失后的重放）只读该绑定，不回落到“文档最新 ParseResult”。已绑定的行必须
--    仍是本租户、本文档的 sample_key=parse 结果，否则拒绝，不改绑（ADR-0005：不静默换成另一份输入）。
-- 2. 成功交卷必须声明所消费的 ParseResult，且与绑定一致；未绑定或不一致一律 invalid，什么都不写。
--    失败交卷不看绑定（绑定之前也可能失败），但同样要过认领校验。
-- 3. 061 的其余语义不变：(locked_by, attempts) 由数据库裁决，失效令牌连失败也写不进去；已完成且
--    产物在时如实回答 already_committed，调用方据此回读，而不是重做或改标失败。
--
-- 061 不改。下面的 DROP + CREATE OR REPLACE 用 8 参签名取代它的 7 参签名：成功交卷从此必须带输入。
-- 迁移按单事务执行，不会留下“两个签名都不在”的中间状态。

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
        RETURN QUERY SELECT 'bound', v_parse.id, v_parse.data, 'existing_binding';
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
    SELECT * INTO v_parse FROM results
    WHERE tenant_id = v_job.tenant_id
      AND document_id = v_job.document_ids[1]
      AND sample_key = 'parse'
    ORDER BY created_at DESC, id DESC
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

DROP FUNCTION IF EXISTS public.commit_capability_job(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB);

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
            locked_by = NULL, locked_at = NULL
        WHERE job_id = p_job_id;
        RETURN QUERY SELECT 'completed', NULL::TEXT;
        RETURN;
    END IF;

    -- 失败交卷：同样受上面的认领校验约束，失效的执行者连失败也写不进去。
    UPDATE processing_jobs
    SET status = 'failed', stage = 'failed', progress = -1,
        error = p_error, finished_at = NOW(), updated_at = NOW(),
        locked_by = NULL, locked_at = NULL
    WHERE job_id = p_job_id;
    RETURN QUERY SELECT 'failed', NULL::TEXT;
END;
$$;

REVOKE ALL ON FUNCTION bind_capability_parse_result(UUID, TEXT, INT)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION bind_capability_parse_result(UUID, TEXT, INT)
    TO service_role;

REVOKE ALL ON FUNCTION commit_capability_job(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB, UUID)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION commit_capability_job(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB, UUID)
    TO service_role;

SELECT pg_notify('pgrst', 'reload schema');
