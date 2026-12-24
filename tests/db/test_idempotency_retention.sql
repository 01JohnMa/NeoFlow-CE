-- 057 的幂等键回收必须经过 admit_parse_request，并保留请求台账和 Job 归属。
DO $$
DECLARE
  v_expired_tenant uuid;
  v_active_tenant uuid;
  v_expired_requester uuid := gen_random_uuid();
  v_active_requester uuid := gen_random_uuid();
  v_expired_document uuid;
  v_active_document uuid;
  v_expired_old_request uuid;
  v_expired_new_request uuid;
  v_active_request uuid;
  v_expired_old_job uuid;
  v_res record;
  v_old_key text := 'retention-key';
  v_old_key_after text;
  v_old_job_request uuid;
  v_old_request_count int;
  v_spec jsonb := '{"capability":"parse","spec_version":"1","input_selection":{},"effective_params":{"parse_mode":"pipeline"},"policy_version":"test"}'::jsonb;
BEGIN
  -- 25 小时前的请求：同 Key、不同内容必须新受理。
  INSERT INTO tenants(name) VALUES ('idempotency-retention-expired') RETURNING id INTO v_expired_tenant;
  INSERT INTO documents(tenant_id, user_id, file_path)
  VALUES (v_expired_tenant, v_expired_requester, '/tmp/expired.pdf')
  RETURNING id INTO v_expired_document;

  SELECT * INTO v_res
  FROM admit_parse_request(
    v_expired_tenant, v_expired_requester, false, ARRAY[v_expired_document],
    v_spec, v_old_key, 'old-fingerprint', 'test', 50, 30, NULL::uuid
  );
  IF v_res.out_status <> 'ok' THEN
    RAISE EXCEPTION 'expired setup admission failed: %/%', v_res.out_status, v_res.out_reason;
  END IF;
  v_expired_old_request := v_res.out_request_id;
  v_expired_old_job := v_res.out_job_ids[1];

  UPDATE job_requests
  SET created_at = NOW() - INTERVAL '25 hours'
  WHERE request_id = v_expired_old_request;
  UPDATE processing_jobs
  SET status = 'completed', stage = 'completed'
  WHERE job_id = v_expired_old_job;

  SELECT * INTO v_res
  FROM admit_parse_request(
    v_expired_tenant, v_expired_requester, false, ARRAY[v_expired_document],
    v_spec, v_old_key, 'new-fingerprint', 'test', 50, 30, NULL::uuid
  );
  IF v_res.out_status <> 'ok' OR v_res.out_request_id IS NULL THEN
    RAISE EXCEPTION 'expired key was not re-admitted: %/%', v_res.out_status, v_res.out_reason;
  END IF;
  v_expired_new_request := v_res.out_request_id;
  IF v_expired_new_request = v_expired_old_request THEN
    RAISE EXCEPTION 'expired key reused the old request row';
  END IF;

  SELECT count(*), max(idempotency_key)
  INTO v_old_request_count, v_old_key_after
  FROM job_requests
  WHERE request_id = v_expired_old_request;
  IF v_old_request_count <> 1 THEN
    RAISE EXCEPTION 'expired request row was not retained';
  END IF;
  IF v_old_key_after IS NOT NULL THEN
    RAISE EXCEPTION 'expired request key was not cleared';
  END IF;

  SELECT request_id INTO v_old_job_request
  FROM processing_jobs
  WHERE job_id = v_expired_old_job;
  IF v_old_job_request IS DISTINCT FROM v_expired_old_request THEN
    RAISE EXCEPTION 'processing job lost its request ownership';
  END IF;

  -- 24 小时内的同 Key、不同内容仍然冲突，同内容仍然复用。
  INSERT INTO tenants(name) VALUES ('idempotency-retention-active') RETURNING id INTO v_active_tenant;
  INSERT INTO documents(tenant_id, user_id, file_path)
  VALUES (v_active_tenant, v_active_requester, '/tmp/active.pdf')
  RETURNING id INTO v_active_document;

  SELECT * INTO v_res
  FROM admit_parse_request(
    v_active_tenant, v_active_requester, false, ARRAY[v_active_document],
    v_spec, v_old_key, 'active-fingerprint', 'test', 50, 30, NULL::uuid
  );
  IF v_res.out_status <> 'ok' THEN
    RAISE EXCEPTION 'active setup admission failed: %/%', v_res.out_status, v_res.out_reason;
  END IF;
  v_active_request := v_res.out_request_id;

  SELECT * INTO v_res
  FROM admit_parse_request(
    v_active_tenant, v_active_requester, false, ARRAY[v_active_document],
    v_spec, v_old_key, 'different-fingerprint', 'test', 50, 30, NULL::uuid
  );
  IF v_res.out_status <> 'conflict'
     OR v_res.out_reason <> 'idempotency_key_reused_with_different_request' THEN
    RAISE EXCEPTION 'unexpired different content was not rejected: %/%', v_res.out_status, v_res.out_reason;
  END IF;

  SELECT * INTO v_res
  FROM admit_parse_request(
    v_active_tenant, v_active_requester, false, ARRAY[v_active_document],
    v_spec, v_old_key, 'active-fingerprint', 'test', 50, 30, NULL::uuid
  );
  IF v_res.out_status <> 'reused'
     OR v_res.out_reason <> 'idempotent_replay'
     OR v_res.out_request_id IS DISTINCT FROM v_active_request
     OR cardinality(v_res.out_job_ids) <> 1 THEN
    RAISE EXCEPTION 'unexpired same content was not reused: %/%', v_res.out_status, v_res.out_reason;
  END IF;

  RAISE NOTICE 'IDEMPOTENCY RETENTION OK: expired key re-admitted, fresh key conflicted/reused';
END
$$;

SELECT 'idempotency retention: admit_parse_request covers expired, conflict, and reused cases' AS message;
