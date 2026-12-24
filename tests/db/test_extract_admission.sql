-- 060 冒烟：Extract 事务受理（admit_extract_request）在迁移链库上的行为。
--
-- 覆盖：文档权限、同内容在途冲突（解析任务不算、终态后可重交、多文件豁免）、幂等键
-- （重放返回同一资源、不同指纹被拒、路由预留的占位记录由受理绑定、保留期、不跨租户外泄）、
-- 活动 Job 上限、入参纵深防御、整笔回滚、执行权限、不写 job_requests。
-- "N 个会话同时提交"的并发用例在 verify_extract_admission_race.sh。
--
-- 运行前后各跑一次 extract_admission_cleanup.sql（tests/db/run.sh 与 test_extract_admission.py 都这么做）。
-- 用例数据按租户 code 与幂等 owner 前缀定位。

-- p_spec 只在省略时取缺省值：显式传 NULL 会原样转交，第 12 步考的正是受理函数对缺失入参的防御。
CREATE FUNCTION pg_temp.gate_admit(
    p_tenant uuid, p_user uuid, p_admin boolean, p_doc uuid,
    p_spec jsonb DEFAULT '{"capability":"extract","spec_version":"1"}'::jsonb,
    p_dedup boolean DEFAULT TRUE,
    p_owner text DEFAULT NULL, p_key text DEFAULT NULL, p_fp text DEFAULT NULL,
    p_reserved boolean DEFAULT FALSE, p_max_active int DEFAULT NULL,
    p_config uuid DEFAULT NULL, p_revision uuid DEFAULT NULL, p_invocation uuid DEFAULT NULL
) RETURNS TABLE(out_status text, out_job_id uuid, out_document_id uuid, out_reason text)
LANGUAGE sql AS $$
    SELECT * FROM public.admit_extract_request(
        p_tenant, p_user, p_admin, p_doc, p_spec,
        p_config, p_revision, p_invocation, p_dedup, p_owner, p_key, p_fp, p_reserved, p_max_active
    )
$$;

DO $$
DECLARE
    v_tenant uuid;
    v_other uuid;
    v_u1 uuid := gen_random_uuid();
    v_u2 uuid := gen_random_uuid();
    v_a1 uuid; v_a2 uuid; v_a3 uuid; v_b1 uuid; v_n1 uuid; v_c1 uuid;
    v_cfg uuid := gen_random_uuid();
    v_invocation uuid := gen_random_uuid();
    v_spec jsonb := ('{"capability":"extract","spec_version":"1","context_policy":"task-context-v2",'
                     || '"effective_params":{"data_schema":{"type":"object","properties":{"name":{"type":"string"}}}}}')::jsonb;
    v_owner text := 'extract-admission:u1';
    v_res record;
    v_job uuid;
    v_job_k uuid;
    v_job_k2 uuid;
    v_job_k9 uuid;
    v_legacy uuid;
    v_count int;
    v_jobs int;
    v_active int;
    v_requests int;
    v_fp text;
    v_resource text;
    v_failed boolean := false;
    v_p1 uuid; v_p2 uuid; v_p3 uuid; v_p4 uuid;
    v_job_p uuid;
    v_fn text := 'public.admit_extract_request(uuid,uuid,boolean,uuid,jsonb,uuid,uuid,uuid,boolean,text,text,text,boolean,int)';
BEGIN
    INSERT INTO tenants (name, code) VALUES ('extract-admission', 'extract-admission') RETURNING id INTO v_tenant;
    INSERT INTO tenants (name, code) VALUES ('extract-admission-other', 'extract-admission-other') RETURNING id INTO v_other;
    -- a1 / a2 / a3 内容相同（a3 属于另一个用户）；b1 内容不同；n1 没有内容哈希；c1 在另一个租户
    INSERT INTO documents (file_name, file_path, tenant_id, user_id, content_hash)
    VALUES ('a1.pdf', '/tmp/extract-admission/a1.pdf', v_tenant, v_u1, 'same-content') RETURNING id INTO v_a1;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id, content_hash)
    VALUES ('a2.pdf', '/tmp/extract-admission/a2.pdf', v_tenant, v_u1, 'same-content') RETURNING id INTO v_a2;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id, content_hash)
    VALUES ('a3.pdf', '/tmp/extract-admission/a3.pdf', v_tenant, v_u2, 'same-content') RETURNING id INTO v_a3;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id, content_hash)
    VALUES ('b1.pdf', '/tmp/extract-admission/b1.pdf', v_tenant, v_u1, 'other-content') RETURNING id INTO v_b1;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id, content_hash)
    VALUES ('n1.pdf', '/tmp/extract-admission/n1.pdf', v_tenant, v_u1, NULL) RETURNING id INTO v_n1;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id, content_hash)
    VALUES ('c1.pdf', '/tmp/extract-admission/c1.pdf', v_other, v_u1, 'same-content') RETURNING id INTO v_c1;
    SELECT count(*) INTO v_jobs FROM processing_jobs WHERE tenant_id IN (v_tenant, v_other);
    SELECT count(*) INTO v_requests FROM job_requests;

    -- 1) 受理成功：Job 带冻结规格入库，配置与平台 Invocation 落在 Job 上
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_a1,
        p_spec => v_spec, p_config => v_cfg, p_invocation => v_invocation);
    IF v_res.out_status <> 'ok' OR v_res.out_reason IS NOT NULL OR v_res.out_job_id IS NULL
       OR v_res.out_document_id IS DISTINCT FROM v_a1 THEN
        RAISE EXCEPTION 'T1 admit expected ok, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    v_job := v_res.out_job_id;
    SELECT count(*) INTO v_count FROM processing_jobs j
     WHERE j.job_id = v_job AND j.tenant_id = v_tenant AND j.created_by = v_u1
       AND j.status = 'queued' AND j.stage = 'queued' AND j.progress = 0 AND j.error IS NULL
       AND j.document_ids = ARRAY[v_a1] AND j.execution_spec = v_spec
       AND j.configuration_id = v_cfg AND j.configuration_revision_id IS NULL
       AND j.platform_invocation_id = v_invocation
       AND j.request_id IS NULL AND j.locked_by IS NULL AND j.attempts = 0;
    IF v_count <> 1 THEN RAISE EXCEPTION 'T1 admitted job is not the frozen queued job (%)', v_count; END IF;
    -- 幂等不迁到 job_requests：受理台账一行都不多
    SELECT count(*) INTO v_count FROM job_requests;
    IF v_count <> v_requests THEN RAISE EXCEPTION 'T1 job_requests changed: % -> %', v_requests, v_count; END IF;

    -- 2) 同内容在途：同一用户的新上传、别的用户同内容的上传都被拒，且不建 Job
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_a2);
    IF v_res.out_status <> 'conflict' OR v_res.out_reason <> 'document_in_active_job' OR v_res.out_job_id IS NOT NULL THEN
        RAISE EXCEPTION 'T2 same content expected conflict, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u2, p_admin => false, p_doc => v_a3);
    IF v_res.out_status <> 'conflict' OR v_res.out_reason <> 'document_in_active_job' THEN
        RAISE EXCEPTION 'T2 another user''s same content expected conflict, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT count(*) INTO v_count FROM processing_jobs WHERE tenant_id IN (v_tenant, v_other);
    IF v_count <> v_jobs + 1 THEN RAISE EXCEPTION 'T2 rejected admissions created jobs (%)', v_count; END IF;

    -- 3) 在途的解析任务不算重复抽取；没有执行规格的在途任务算
    UPDATE processing_jobs SET status = 'completed', stage = 'completed' WHERE job_id = v_job;
    INSERT INTO processing_jobs (job_id, status, stage, tenant_id, document_ids, execution_spec)
    VALUES (gen_random_uuid(), 'queued', 'queued', v_tenant, ARRAY[v_a1], '{"capability":"parse","spec_version":"1"}'::jsonb);
    INSERT INTO processing_jobs (job_id, status, stage, tenant_id, document_ids)
    VALUES (gen_random_uuid(), 'queued', 'queued', v_tenant, ARRAY[v_a3]) RETURNING job_id INTO v_legacy;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_a2);
    IF v_res.out_status <> 'conflict' OR v_res.out_reason <> 'document_in_active_job' THEN
        RAISE EXCEPTION 'T3 in-flight job without execution spec expected conflict, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    UPDATE processing_jobs SET status = 'failed', stage = 'failed' WHERE job_id = v_legacy;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_a2);
    IF v_res.out_status <> 'ok' THEN
        RAISE EXCEPTION 'T3 in-flight parse job must not block, got %/%', v_res.out_status, v_res.out_reason;
    END IF;

    -- 4) 多文件拼装的提交由调用方关掉同内容检查；没有内容哈希的文档无从比较
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_a1,
        p_dedup => false);
    IF v_res.out_status <> 'ok' THEN
        RAISE EXCEPTION 'T4 assembled submission (dedup off) expected ok, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1);
    IF v_res.out_status <> 'ok' THEN
        RAISE EXCEPTION 'T4 document without content hash expected ok, got %/%', v_res.out_status, v_res.out_reason;
    END IF;

    -- 5) 在途任务都到终态之后，同一份内容可以重新提交
    UPDATE processing_jobs SET status = 'completed', stage = 'completed'
     WHERE tenant_id = v_tenant AND status IN ('queued', 'processing');
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_a1);
    IF v_res.out_status <> 'ok' OR v_res.out_job_id = v_job THEN
        RAISE EXCEPTION 'T5 resubmission after terminal expected a new job, got %/%', v_res.out_status, v_res.out_reason;
    END IF;

    -- 6) 文档权限：不是所有者 → not_found；租户管理员可以；别的租户的文档 → not_found；未知租户 → forbidden
    --    （管理员那一步用 n1：它没有在途任务，不会被同内容冲突挡住）
    SELECT count(*) INTO v_jobs FROM processing_jobs WHERE tenant_id IN (v_tenant, v_other);
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u2, p_admin => false, p_doc => v_a1);
    IF v_res.out_status <> 'not_found' OR v_res.out_reason <> 'document_unavailable' THEN
        RAISE EXCEPTION 'T6 non-owner expected not_found, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u2, p_admin => true, p_doc => v_n1);
    IF v_res.out_status <> 'ok' THEN
        RAISE EXCEPTION 'T6 tenant admin expected ok, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => true, p_doc => v_c1);
    IF v_res.out_status <> 'not_found' THEN
        RAISE EXCEPTION 'T6 another tenant''s document expected not_found, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => gen_random_uuid(), p_user => v_u1, p_admin => true, p_doc => v_a1);
    IF v_res.out_status <> 'forbidden' OR v_res.out_reason <> 'tenant_unknown' THEN
        RAISE EXCEPTION 'T6 unknown tenant expected forbidden, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT count(*) INTO v_count FROM processing_jobs WHERE tenant_id IN (v_tenant, v_other);
    IF v_count <> v_jobs + 1 THEN RAISE EXCEPTION 'T6 rejected admissions created jobs (%)', v_count; END IF;

    -- 7) 幂等键：首次受理把记录绑定到新 Job；同键同指纹返回同一 Job（先于在途冲突判定）；
    --    同键不同指纹被拒。被拒与重放都不建 Job。
    SELECT count(*) INTO v_jobs FROM processing_jobs WHERE tenant_id IN (v_tenant, v_other);
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_b1,
        p_owner => v_owner, p_key => 'K1', p_fp => 'fp1');
    IF v_res.out_status <> 'ok' THEN
        RAISE EXCEPTION 'T7 keyed admission expected ok, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    v_job_k := v_res.out_job_id;
    SELECT fingerprint, resource_id INTO v_fp, v_resource FROM idempotency_records
     WHERE owner = v_owner AND operation = 'extract-jobs' AND idempotency_key = 'K1';
    IF NOT FOUND OR v_fp <> 'fp1' OR v_resource IS DISTINCT FROM v_job_k::text THEN
        RAISE EXCEPTION 'T7 idempotency record expected fp1 -> %, got % -> %',
            v_job_k, coalesce(v_fp, '<missing>'), coalesce(v_resource, '<unbound>');
    END IF;
    -- a1 上有在途任务：幂等重放仍返回原任务，而不是被挡成在途冲突
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_a1,
        p_owner => v_owner, p_key => 'K1', p_fp => 'fp1');
    IF v_res.out_status <> 'reused' OR v_res.out_reason <> 'idempotent_replay'
       OR v_res.out_job_id <> v_job_k OR v_res.out_document_id <> v_b1 THEN
        RAISE EXCEPTION 'T7 idempotent replay expected the original job, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_a1,
        p_owner => v_owner, p_key => 'K1', p_fp => 'fp2');
    IF v_res.out_status <> 'conflict' OR v_res.out_reason <> 'idempotency_key_reused_with_different_request'
       OR v_res.out_job_id IS NOT NULL THEN
        RAISE EXCEPTION 'T7 key reused with another fingerprint expected conflict, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT count(*) INTO v_count FROM processing_jobs WHERE tenant_id IN (v_tenant, v_other);
    IF v_count <> v_jobs + 1 THEN RAISE EXCEPTION 'T7 replay / conflict created jobs (%)', v_count; END IF;

    -- 8) 路由预留的占位记录（同指纹、未绑定）：声明"这是我预留的"那次受理才绑定它；
    --    （这几步用 n1：它没有内容哈希，不会在途冲突判定处被挡住；重放先于在途冲突已由 T7 覆盖）
    --    没声明的看到的是 in_use；指纹对不上的一律 conflict。占位记录在此之前保持未绑定。
    INSERT INTO idempotency_records (owner, operation, idempotency_key, fingerprint, resource_id)
    VALUES (v_owner, 'extract-jobs', 'K2', 'fp-x', NULL);
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1,
        p_owner => v_owner, p_key => 'K2', p_fp => 'fp-x');
    IF v_res.out_status <> 'in_use' OR v_res.out_reason <> 'idempotency_key_in_use' THEN
        RAISE EXCEPTION 'T8 someone else''s placeholder expected in_use, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1,
        p_owner => v_owner, p_key => 'K2', p_fp => 'fp-y', p_reserved => true);
    IF v_res.out_status <> 'conflict' OR v_res.out_reason <> 'idempotency_key_reused_with_different_request' THEN
        RAISE EXCEPTION 'T8 placeholder with another fingerprint expected conflict, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT resource_id INTO v_resource FROM idempotency_records
     WHERE owner = v_owner AND operation = 'extract-jobs' AND idempotency_key = 'K2';
    IF v_resource IS NOT NULL THEN RAISE EXCEPTION 'T8 placeholder was bound by a rejected admission: %', v_resource; END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1,
        p_owner => v_owner, p_key => 'K2', p_fp => 'fp-x', p_reserved => true);
    IF v_res.out_status <> 'ok' THEN
        RAISE EXCEPTION 'T8 reserved placeholder expected ok, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    v_job_k2 := v_res.out_job_id;
    SELECT resource_id INTO v_resource FROM idempotency_records
     WHERE owner = v_owner AND operation = 'extract-jobs' AND idempotency_key = 'K2';
    IF v_resource IS DISTINCT FROM v_job_k2::text THEN
        RAISE EXCEPTION 'T8 placeholder not bound to the admitted job: %', coalesce(v_resource, '<unbound>');
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1,
        p_owner => v_owner, p_key => 'K2', p_fp => 'fp-x', p_reserved => true);
    IF v_res.out_status <> 'reused' OR v_res.out_job_id <> v_job_k2 THEN
        RAISE EXCEPTION 'T8 replay after binding expected the bound job, got %/%', v_res.out_status, v_res.out_reason;
    END IF;

    -- 9) 保留期：过期的键可以配新的内容重新受理，记录被新受理替换
    UPDATE idempotency_records SET created_at = NOW() - INTERVAL '25 hours'
     WHERE owner = v_owner AND idempotency_key = 'K1';
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1,
        p_owner => v_owner, p_key => 'K1', p_fp => 'fp9');
    IF v_res.out_status <> 'ok' OR v_res.out_job_id = v_job_k THEN
        RAISE EXCEPTION 'T9 expired key with new content expected a new admission, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    v_job_k9 := v_res.out_job_id;
    SELECT count(*), min(fingerprint), min(resource_id) INTO v_count, v_fp, v_resource
     FROM idempotency_records
     WHERE owner = v_owner AND operation = 'extract-jobs' AND idempotency_key = 'K1';
    IF v_count <> 1 OR v_fp <> 'fp9' OR v_resource IS DISTINCT FROM v_job_k9::text THEN
        RAISE EXCEPTION 'T9 expired record was not replaced by the new admission: % rows, fp=%, resource=%',
            v_count, coalesce(v_fp, '<missing>'), coalesce(v_resource, '<unbound>');
    END IF;

    -- 10) owner 可以跨租户：记录指向的是别的租户的 Job 时，不把那个 Job 交出去
    SELECT count(*) INTO v_jobs FROM processing_jobs WHERE tenant_id IN (v_tenant, v_other);
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_other, p_user => v_u1, p_admin => false, p_doc => v_c1,
        p_owner => v_owner, p_key => 'K2', p_fp => 'fp-x');
    IF v_res.out_status <> 'conflict' OR v_res.out_reason <> 'idempotency_key_reused_with_different_request'
       OR v_res.out_job_id IS NOT NULL THEN
        RAISE EXCEPTION 'T10 key bound in another tenant expected conflict, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT count(*) INTO v_count FROM processing_jobs WHERE tenant_id IN (v_tenant, v_other);
    IF v_count <> v_jobs THEN RAISE EXCEPTION 'T10 cross-tenant replay created a job'; END IF;

    -- 11) 活动 Job 上限：不传就不限；传了按"在途数 + 1"比较
    SELECT count(*) INTO v_active FROM processing_jobs
     WHERE tenant_id = v_tenant AND status IN ('queued', 'processing');
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1,
        p_max_active => v_active);
    IF v_res.out_status <> 'limit_exceeded' OR v_res.out_reason <> 'max_active_jobs_per_tenant' THEN
        RAISE EXCEPTION 'T11 expected limit_exceeded at the cap, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1,
        p_max_active => v_active + 1);
    IF v_res.out_status <> 'ok' THEN
        RAISE EXCEPTION 'T11 expected ok one below the cap, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1);
    IF v_res.out_status <> 'ok' THEN
        RAISE EXCEPTION 'T11 expected ok without a cap, got %/%', v_res.out_status, v_res.out_reason;
    END IF;

    -- 12) 入参纵深防御：缺文档、执行规格不是对象、带幂等键却缺 owner 或指纹
    SELECT count(*) INTO v_jobs FROM processing_jobs WHERE tenant_id IN (v_tenant, v_other);
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => NULL);
    IF v_res.out_status <> 'invalid' OR v_res.out_reason <> 'document_missing' THEN
        RAISE EXCEPTION 'T12 expected invalid/document_missing, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1,
        p_spec => NULL::jsonb);
    IF v_res.out_status <> 'invalid' OR v_res.out_reason <> 'execution_spec_invalid' THEN
        RAISE EXCEPTION 'T12 expected invalid/execution_spec_invalid, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1,
        p_spec => '[]'::jsonb);
    IF v_res.out_status <> 'invalid' OR v_res.out_reason <> 'execution_spec_invalid' THEN
        RAISE EXCEPTION 'T12 expected invalid for a non-object spec, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1,
        p_key => 'K3', p_fp => 'fp3');
    IF v_res.out_status <> 'invalid' OR v_res.out_reason <> 'idempotency_incomplete' THEN
        RAISE EXCEPTION 'T12 key without owner expected invalid, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1,
        p_owner => v_owner, p_key => 'K3');
    IF v_res.out_status <> 'invalid' OR v_res.out_reason <> 'idempotency_incomplete' THEN
        RAISE EXCEPTION 'T12 key without fingerprint expected invalid, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    SELECT count(*) INTO v_count FROM processing_jobs WHERE tenant_id IN (v_tenant, v_other);
    IF v_count <> v_jobs THEN RAISE EXCEPTION 'T12 invalid admissions created jobs'; END IF;
    IF EXISTS (SELECT 1 FROM idempotency_records WHERE idempotency_key = 'K3') THEN
        RAISE EXCEPTION 'T12 invalid admission left an idempotency record';
    END IF;

    -- 13) Job 建不出来时整笔回滚：先写进去的幂等记录不留下
    BEGIN
        -- configuration_revision_id 指向不存在的 Revision：Job 入库违反外键
        PERFORM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_n1,
            p_owner => v_owner, p_key => 'K5', p_fp => 'fp5', p_revision => gen_random_uuid());
        RAISE EXCEPTION 'T13 the job insert was expected to fail';
    EXCEPTION
        WHEN foreign_key_violation THEN v_failed := true;
    END;
    IF NOT v_failed THEN RAISE EXCEPTION 'T13 rollback branch did not run'; END IF;
    IF EXISTS (SELECT 1 FROM idempotency_records WHERE owner = v_owner AND idempotency_key = 'K5') THEN
        RAISE EXCEPTION 'T13 rolled-back admission left its idempotency record';
    END IF;

    -- 14) 执行权限：只有 service_role 能执行（库的默认权限会把新函数发给 anon / authenticated）
    IF has_function_privilege('anon', v_fn, 'EXECUTE')
       OR has_function_privilege('authenticated', v_fn, 'EXECUTE')
       OR NOT has_function_privilege('service_role', v_fn, 'EXECUTE') THEN
        RAISE EXCEPTION 'T14 admit_extract_request must be executable by service_role only';
    END IF;
    IF has_function_privilege('anon', 'public.delete_document_guarded(uuid,uuid,boolean)', 'EXECUTE') THEN
        RAISE EXCEPTION 'T14 delete_document_guarded must not be executable by anon';
    END IF;

    -- 16) 被拒的受理不留下毒化的幂等键：全新建键遇到在途冲突、占位绑定后冲突、活动上限
    INSERT INTO documents (file_name, file_path, tenant_id, user_id, content_hash)
    VALUES ('poison1.pdf', '/tmp/extract-admission/poison1.pdf', v_tenant, v_u1, 'poison-content') RETURNING id INTO v_p1;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id, content_hash)
    VALUES ('poison2.pdf', '/tmp/extract-admission/poison2.pdf', v_tenant, v_u1, 'poison-content') RETURNING id INTO v_p2;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_p1);
    IF v_res.out_status <> 'ok' THEN
        RAISE EXCEPTION 'T16 fixture job expected ok, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    v_job_p := v_res.out_job_id;

    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_p2,
        p_owner => v_owner, p_key => 'K-poison', p_fp => 'fp-poison');
    IF v_res.out_status <> 'conflict' OR v_res.out_reason <> 'document_in_active_job' THEN
        RAISE EXCEPTION 'T16 fresh-key active-conflict expected conflict/document_in_active_job, got %/%',
            v_res.out_status, v_res.out_reason;
    END IF;
    IF EXISTS (SELECT 1 FROM idempotency_records
                WHERE owner = v_owner AND operation = 'extract-jobs' AND idempotency_key = 'K-poison') THEN
        RAISE EXCEPTION 'T16 a rejected admission left a fresh idempotency record pointing at no Job';
    END IF;
    UPDATE processing_jobs SET status = 'completed' WHERE job_id = v_job_p;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_p2,
        p_owner => v_owner, p_key => 'K-poison', p_fp => 'fp-poison');
    IF v_res.out_status <> 'ok' THEN
        RAISE EXCEPTION 'T16 the same key should admit after the conflicting job is terminal, got %/%',
            v_res.out_status, v_res.out_reason;
    END IF;
    SELECT resource_id INTO v_resource FROM idempotency_records
     WHERE owner = v_owner AND operation = 'extract-jobs' AND idempotency_key = 'K-poison';
    IF v_resource IS DISTINCT FROM v_res.out_job_id::text THEN
        RAISE EXCEPTION 'T16 the retried key bound to %, expected the new Job %', v_resource, v_res.out_job_id;
    END IF;
    v_job_p := v_res.out_job_id;

    INSERT INTO documents (file_name, file_path, tenant_id, user_id, content_hash)
    VALUES ('poison3.pdf', '/tmp/extract-admission/poison3.pdf', v_tenant, v_u1, 'poison-content') RETURNING id INTO v_p3;
    INSERT INTO idempotency_records (owner, operation, idempotency_key, fingerprint, resource_id)
    VALUES (v_owner, 'extract-jobs', 'K-poison-reserved', 'fp-poison-reserved', NULL);
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_p3,
        p_owner => v_owner, p_key => 'K-poison-reserved', p_fp => 'fp-poison-reserved', p_reserved => TRUE);
    IF v_res.out_status <> 'conflict' OR v_res.out_reason <> 'document_in_active_job' THEN
        RAISE EXCEPTION 'T16 reserved-key active-conflict expected conflict/document_in_active_job, got %/%',
            v_res.out_status, v_res.out_reason;
    END IF;
    SELECT resource_id INTO v_resource FROM idempotency_records
     WHERE owner = v_owner AND operation = 'extract-jobs' AND idempotency_key = 'K-poison-reserved';
    IF v_resource IS NOT NULL THEN
        RAISE EXCEPTION 'T16 a rejected reserved-key admission left resource_id=%', v_resource;
    END IF;
    UPDATE processing_jobs SET status = 'completed' WHERE job_id = v_job_p;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_p3,
        p_owner => v_owner, p_key => 'K-poison-reserved', p_fp => 'fp-poison-reserved', p_reserved => TRUE);
    IF v_res.out_status <> 'ok' THEN
        RAISE EXCEPTION 'T16 the reserved key should admit after the conflicting job is terminal, got %/%',
            v_res.out_status, v_res.out_reason;
    END IF;

    INSERT INTO documents (file_name, file_path, tenant_id, user_id, content_hash)
    VALUES ('limit1.pdf', '/tmp/extract-admission/limit1.pdf', v_tenant, v_u1, 'limit-content') RETURNING id INTO v_p4;
    SELECT * INTO v_res FROM pg_temp.gate_admit(p_tenant => v_tenant, p_user => v_u1, p_admin => false, p_doc => v_p4,
        p_owner => v_owner, p_key => 'K-poison-limit', p_fp => 'fp-poison-limit', p_max_active => 0);
    IF v_res.out_status <> 'limit_exceeded' THEN
        RAISE EXCEPTION 'T16 fresh-key limit expected limit_exceeded, got %/%', v_res.out_status, v_res.out_reason;
    END IF;
    IF EXISTS (SELECT 1 FROM idempotency_records
                WHERE owner = v_owner AND operation = 'extract-jobs' AND idempotency_key = 'K-poison-limit') THEN
        RAISE EXCEPTION 'T16 a limit_exceeded admission left a fresh idempotency record';
    END IF;

    -- 15) 全程不写受理台账
    SELECT count(*) INTO v_count FROM job_requests;
    IF v_count <> v_requests THEN
        RAISE EXCEPTION 'T15 job_requests changed over the run: % -> %', v_requests, v_count;
    END IF;

    RAISE NOTICE 'EXTRACT ADMISSION OK: 权限、同内容在途冲突、幂等重放/冲突/占位绑定/保留期、上限、回滚、执行权限';
END
$$;

SELECT 'extract admission: admit_extract_request admits in one transaction' AS message;
