-- 058：为任务保存对外 token 用量。
-- 迁移前完成的 Job 此列为空，读取侧按 0 或结果 engine 的 calls 求和返回。
-- 解析服务（MinerU）不报告 token，解析 Job 不写此列。

ALTER TABLE processing_jobs
    ADD COLUMN IF NOT EXISTS usage JSONB;

COMMENT ON COLUMN processing_jobs.usage IS
    '抽取 Job 终态 token 用量：input_tokens/output_tokens/total_tokens/model_requests；迁移前的 Job 与解析 Job 为空';

CREATE OR REPLACE FUNCTION normalize_processing_usage(p_usage JSONB)
RETURNS JSONB
LANGUAGE SQL
IMMUTABLE
AS $$
    SELECT jsonb_build_object(
        'input_tokens', GREATEST(COALESCE((p_usage->>'input_tokens')::INT, 0), 0),
        'output_tokens', GREATEST(COALESCE((p_usage->>'output_tokens')::INT, 0), 0),
        'total_tokens', GREATEST(COALESCE((p_usage->>'input_tokens')::INT, 0), 0)
                       + GREATEST(COALESCE((p_usage->>'output_tokens')::INT, 0), 0),
        'model_requests', GREATEST(COALESCE((p_usage->>'model_requests')::INT, 0), 0)
    )
$$;

-- 在现有 commit_extract_job（含 047 截止检查与质量素材留存）外再包一层，
-- 不复制其函数体；重复执行时已包过则跳过改名。
DO $$
BEGIN
    IF to_regprocedure('public.commit_extract_job_before_usage(uuid,text,integer,text,text,jsonb,jsonb)') IS NULL THEN
        ALTER FUNCTION public.commit_extract_job(uuid,text,integer,text,text,jsonb,jsonb)
            RENAME TO commit_extract_job_before_usage;
    END IF;
END;
$$;

REVOKE ALL ON FUNCTION commit_extract_job_before_usage(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB)
    FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION commit_extract_job(
    p_job_id UUID,
    p_worker_id TEXT,
    p_attempts INT,
    p_outcome TEXT,
    p_error TEXT DEFAULT NULL,
    p_extract_data JSONB DEFAULT NULL,
    p_engine JSONB DEFAULT NULL
)
RETURNS TABLE (out_status TEXT, out_reason TEXT)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_result RECORD;
BEGIN
    FOR v_result IN
        SELECT * FROM commit_extract_job_before_usage(
            p_job_id, p_worker_id, p_attempts, p_outcome,
            p_error, p_extract_data, p_engine
        )
    LOOP
        IF v_result.out_status IN ('completed', 'failed') THEN
            UPDATE processing_jobs
            SET usage = normalize_processing_usage(COALESCE(p_engine->'usage', '{}'::JSONB))
            WHERE job_id = p_job_id;
        END IF;
        RETURN QUERY SELECT v_result.out_status, v_result.out_reason;
    END LOOP;
END;
$$;

REVOKE ALL ON FUNCTION normalize_processing_usage(JSONB) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION commit_extract_job(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION commit_extract_job(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB)
    TO service_role;
SELECT pg_notify('pgrst', 'reload schema');
