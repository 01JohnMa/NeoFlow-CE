-- 删除文档（delete_document_guarded）在真实列类型上的行为。
-- 跑在完整迁移链的库里：documents.file_path 是 varchar(1000)，最小 schema 里是 text，测不出类型不一致。
\set ON_ERROR_STOP on

BEGIN;

DO $$
DECLARE
  v_tenant uuid := gen_random_uuid();
  v_owner uuid := gen_random_uuid();
  v_idle uuid := gen_random_uuid();
  v_busy uuid := gen_random_uuid();
  v_res record;
BEGIN
  INSERT INTO tenants (id, name, code) VALUES (v_tenant, 'delete-gate', 'delete-gate');
  INSERT INTO documents (id, tenant_id, user_id, original_file_name, file_name, file_path)
  VALUES (v_idle, v_tenant, v_owner, 'idle.pdf', 'idle.pdf', '/uploads/idle.pdf'),
         (v_busy, v_tenant, v_owner, 'busy.pdf', 'busy.pdf', '/uploads/busy.pdf');
  INSERT INTO processing_jobs (job_id, tenant_id, status, stage, document_ids)
  VALUES (gen_random_uuid(), v_tenant, 'queued', 'queued', ARRAY[v_busy]);

  SELECT * INTO v_res FROM delete_document_guarded(v_idle, gen_random_uuid(), false);
  IF v_res.out_status <> 'not_found' THEN RAISE EXCEPTION '别人的文档应回 not_found，得到 %', v_res; END IF;

  SELECT * INTO v_res FROM delete_document_guarded(v_busy, v_owner, false);
  IF v_res.out_status <> 'conflict' THEN RAISE EXCEPTION '有任务在跑应回 conflict，得到 %', v_res; END IF;

  SELECT * INTO v_res FROM delete_document_guarded(v_idle, v_owner, false);
  IF v_res.out_status <> 'ok' OR v_res.out_file_path <> '/uploads/idle.pdf' THEN
    RAISE EXCEPTION '应删除并带回文件路径，得到 %', v_res;
  END IF;
  IF EXISTS (SELECT 1 FROM documents WHERE id = v_idle) THEN RAISE EXCEPTION '文档行没有删掉'; END IF;

  RAISE NOTICE 'DELETE DOCUMENT OK';
END $$;

ROLLBACK;
