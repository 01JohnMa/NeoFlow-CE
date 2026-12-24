-- 062: strategy profile is initialized once and remains stable across attempts.
DO $$
DECLARE
    v_tenant uuid;
    v_document uuid;
    v_job uuid := gen_random_uuid();
    v_status text;
    v_profile jsonb;
    v_expected jsonb := '{"version":"strategy-profile-v1","sha256":"abc","policy":{"strategy":"full_document"}}'::jsonb;
BEGIN
    INSERT INTO tenants (name, code)
    VALUES ('strategy-profile-gate', 'strategy-profile-gate')
    RETURNING id INTO v_tenant;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('profile.pdf', '/tmp/profile.pdf', v_tenant, gen_random_uuid())
    RETURNING id INTO v_document;
    INSERT INTO processing_jobs (
        job_id, status, stage, progress, tenant_id, document_ids,
        locked_by, attempts, created_at, updated_at
    ) VALUES (
        v_job, 'processing', 'llm', 70, v_tenant, ARRAY[v_document],
        'profile-worker', 1, now(), now()
    );

    SELECT out_status, out_profile INTO v_status, v_profile
    FROM ensure_extract_strategy_profile(v_job, 'profile-worker', 1, v_expected);
    IF v_status <> 'initialized' OR v_profile <> v_expected THEN
        RAISE EXCEPTION 'profile initialization failed: %/%', v_status, v_profile;
    END IF;

    SELECT out_status, out_profile INTO v_status, v_profile
    FROM ensure_extract_strategy_profile(
        v_job, 'profile-worker', 2,
        '{"version":"strategy-profile-v1","sha256":"different","policy":{"strategy":"other"}}'::jsonb
    );
    IF v_status <> 'stale_token' THEN
        RAISE EXCEPTION 'stale profile attempt expected stale_token, got %', v_status;
    END IF;
    SELECT out_status, out_profile INTO v_status, v_profile
    FROM ensure_extract_strategy_profile(v_job, 'profile-worker', 1, '{"other":"policy"}'::jsonb);
    IF v_status <> 'existing' OR v_profile <> v_expected THEN
        RAISE EXCEPTION 'profile must remain stable: %/%', v_status, v_profile;
    END IF;

    RAISE NOTICE 'STRATEGY PROFILE OK: initialized once and stable';
END $$;
