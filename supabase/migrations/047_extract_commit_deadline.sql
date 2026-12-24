-- Check the deadline after obtaining the Job row lock. A completed commit remains
-- recoverable after its response or a later retry crosses the deadline.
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
    v_job processing_jobs%ROWTYPE;
    v_deadline TIMESTAMPTZ;
    v_result RECORD;
BEGIN
    SELECT * INTO v_job
    FROM processing_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF p_outcome = 'ok'
       AND v_job.status = 'processing'
       AND v_job.locked_by IS NOT DISTINCT FROM p_worker_id
       AND v_job.attempts IS NOT DISTINCT FROM p_attempts THEN
        v_deadline := NULLIF(v_job.execution_budget->>'deadline', '')::TIMESTAMPTZ;
        IF v_deadline IS NOT NULL AND clock_timestamp() >= v_deadline THEN
            RETURN QUERY SELECT 'expired', 'deadline_exceeded';
            RETURN;
        END IF;
    END IF;

    FOR v_result IN
        SELECT * FROM commit_extract_job_before_quality(
            p_job_id, p_worker_id, p_attempts, p_outcome,
            p_error, p_extract_data, p_engine
        )
    LOOP
        IF v_result.out_status = 'completed' AND p_outcome = 'ok' THEN
            BEGIN
                SELECT * INTO v_job FROM processing_jobs WHERE job_id = p_job_id;
                INSERT INTO quality_extract_artifacts
                VALUES (
                    p_job_id,
                    v_job.tenant_id,
                    jsonb_build_object(
                        'job', to_jsonb(v_job),
                        'result', (
                            SELECT to_jsonb(r) || jsonb_build_object(
                                'data', p_extract_data, 'engine', p_engine,
                                'job_id', p_job_id, 'tenant_id', v_job.tenant_id
                            )
                            FROM results r
                            WHERE r.job_id = p_job_id AND r.sample_key = 'extract'
                        ),
                        'storage_consistent', (
                            SELECT r.data = p_extract_data AND r.engine = p_engine
                                AND r.tenant_id = v_job.tenant_id
                            FROM results r
                            WHERE r.job_id = p_job_id AND r.sample_key = 'extract'
                        ),
                        'parse', (
                            SELECT snapshot FROM quality_parse_artifacts
                            WHERE job_id = p_job_id
                        ),
                        'document_hash', (
                            SELECT snapshot->'engine'->>'source_document_hash'
                            FROM quality_parse_artifacts WHERE job_id = p_job_id
                        ),
                        'trusted_execution', true
                    )
                )
                ON CONFLICT DO NOTHING;
            EXCEPTION WHEN OTHERS THEN
                RAISE WARNING 'quality execution capture unavailable; extraction continues, promotion fails closed';
            END;
        END IF;
        RETURN QUERY SELECT v_result.out_status, v_result.out_reason;
    END LOOP;
END;
$$;

REVOKE ALL ON FUNCTION commit_extract_job(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION commit_extract_job(UUID, TEXT, INT, TEXT, TEXT, JSONB, JSONB)
    TO service_role;
SELECT pg_notify('pgrst', 'reload schema');
