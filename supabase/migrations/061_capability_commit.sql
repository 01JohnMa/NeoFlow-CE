-- 061: claim-aware atomic commit for ParseResult consumers (Classify/Split).
-- Keep the public capability contract unchanged; only replace the old two-write path.

CREATE OR REPLACE FUNCTION commit_capability_job(
    p_job_id UUID,
    p_worker_id TEXT,
    p_attempts INT,
    p_outcome TEXT,
    p_error TEXT,
    p_result_data JSONB,
    p_engine JSONB
)
RETURNS TABLE (out_status TEXT, out_reason TEXT)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_job processing_jobs%ROWTYPE;
    v_document_id UUID;
BEGIN
    SELECT * INTO v_job FROM processing_jobs WHERE job_id = p_job_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'not_found', 'job_unknown';
        RETURN;
    END IF;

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
        v_document_id := (v_job.document_ids)[1];
        IF p_result_data IS NULL OR jsonb_typeof(p_result_data) NOT IN ('object', 'array') THEN
            RETURN QUERY SELECT 'invalid', 'result_data_invalid';
            RETURN;
        END IF;
        INSERT INTO results (
            tenant_id, job_id, document_id, config_revision_id,
            sample_key, data, engine
        ) VALUES (
            v_job.tenant_id, p_job_id, v_document_id, v_job.configuration_revision_id,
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

    UPDATE processing_jobs
    SET status = 'failed', stage = 'failed', progress = -1,
        error = p_error, finished_at = NOW(), updated_at = NOW(),
        locked_by = NULL, locked_at = NULL
    WHERE job_id = p_job_id;
    RETURN QUERY SELECT 'failed', NULL::TEXT;
END;
$$;

REVOKE ALL ON FUNCTION commit_capability_job(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION commit_capability_job(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB)
    TO service_role;

SELECT pg_notify('pgrst', 'reload schema');
