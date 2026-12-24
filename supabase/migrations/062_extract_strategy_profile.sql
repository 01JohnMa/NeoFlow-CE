-- 062: freeze the strategy policy at first Extract execution, outside strict revision envelope.

CREATE OR REPLACE FUNCTION ensure_extract_strategy_profile(
    p_job_id UUID,
    p_worker_id TEXT,
    p_attempts INT,
    p_profile JSONB
)
RETURNS TABLE (out_status TEXT, out_profile JSONB)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_job processing_jobs%ROWTYPE;
    v_budget JSONB;
BEGIN
    SELECT * INTO v_job FROM processing_jobs WHERE job_id = p_job_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'not_found', NULL::JSONB;
        RETURN;
    END IF;
    IF v_job.status <> 'processing'
       OR v_job.locked_by IS DISTINCT FROM p_worker_id
       OR v_job.attempts IS DISTINCT FROM p_attempts THEN
        RETURN QUERY SELECT 'stale_token', NULL::JSONB;
        RETURN;
    END IF;
    IF p_profile IS NULL OR jsonb_typeof(p_profile) <> 'object' THEN
        RETURN QUERY SELECT 'invalid', NULL::JSONB;
        RETURN;
    END IF;

    v_budget := COALESCE(v_job.execution_budget, '{}'::JSONB);
    IF v_budget ? 'strategy_profile' THEN
        RETURN QUERY SELECT 'existing', v_budget->'strategy_profile';
        RETURN;
    END IF;

    v_budget := jsonb_set(v_budget, '{strategy_profile}', p_profile, TRUE);
    UPDATE processing_jobs
    SET execution_budget = v_budget, updated_at = NOW()
    WHERE job_id = p_job_id;
    RETURN QUERY SELECT 'initialized', p_profile;
END;
$$;

REVOKE ALL ON FUNCTION ensure_extract_strategy_profile(UUID, TEXT, INT, JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION ensure_extract_strategy_profile(UUID, TEXT, INT, JSONB)
    TO service_role;

SELECT pg_notify('pgrst', 'reload schema');
