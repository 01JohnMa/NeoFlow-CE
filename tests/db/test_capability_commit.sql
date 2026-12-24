-- 061 + 063：Classify/Split 输入绑定与认领感知原子交卷（迁移链库，真实函数栈）。
--
--   B  输入绑定：首次按 tenant + document 固定 ParseResult，重试只读绑定；交卷只接受与绑定一致的输入
--   R  重放：响应丢失后重发同一交卷 → already_committed，结果与 Job 行不被改写；迟到的失败被拒
--   L  真实失锁：租约过期后被 claim_next_processing_job 重新认领，旧执行者的绑定、成功交卷、失败交卷
--      全部被数据库拒绝且什么都不写；新执行者才能绑定和交卷
--   P  权限：两个函数只有 service_role 能执行，061 的无绑定签名不再存在
BEGIN;

DO $$
DECLARE
    v_tenant uuid;
    v_other_tenant uuid;
    v_document uuid;
    v_parse uuid;
    v_newer_parse uuid;
    v_job uuid := gen_random_uuid();
    v_unbound uuid := gen_random_uuid();
    v_lost uuid := gen_random_uuid();
    v_status text;
    v_reason text;
    v_bound_id uuid;
    v_bound_data jsonb;
    v_worker text;
    v_attempts int;
    v_count int;
    v_job_before jsonb;
    v_result_before jsonb;
    v_data jsonb := '{"label":"invoice","confidence":0.9}'::jsonb;
    v_engine jsonb := '{"capability":"classify"}'::jsonb;
BEGIN
    IF to_regprocedure('public.commit_capability_job(uuid,text,integer,text,text,jsonb,jsonb,uuid)') IS NULL THEN
        RAISE EXCEPTION '交卷函数不是 063 的定义：本文件只能跑在应用了 063 的库上';
    END IF;

    INSERT INTO tenants (name, code)
    VALUES ('capability-commit-gate', 'capability-commit-gate')
    RETURNING id INTO v_tenant;
    INSERT INTO tenants (name, code)
    VALUES ('capability-commit-other', 'capability-commit-other')
    RETURNING id INTO v_other_tenant;
    INSERT INTO documents (file_name, file_path, tenant_id, user_id)
    VALUES ('capability.pdf', '/tmp/capability.pdf', v_tenant, gen_random_uuid())
    RETURNING id INTO v_document;

    -- 同一文档上按时间递增的四份结果：旧 ParseResult、本租户最新 ParseResult、挂在本文档上的别的租户的
    -- ParseResult、一份更新的非 parse 结果。绑定只认 tenant + document + sample_key=parse 的最新一份。
    INSERT INTO results (tenant_id, document_id, sample_key, data, engine, created_at)
    VALUES (v_tenant, v_document, 'parse', '{"markdown":"old"}'::jsonb, '{}'::jsonb, NOW() - INTERVAL '4 hours');
    INSERT INTO results (tenant_id, document_id, sample_key, data, engine, created_at)
    VALUES (v_tenant, v_document, 'parse', '{"markdown":"latest"}'::jsonb, '{}'::jsonb, NOW() - INTERVAL '3 hours')
    RETURNING id INTO v_parse;
    INSERT INTO results (tenant_id, document_id, sample_key, data, engine, created_at)
    VALUES (v_other_tenant, v_document, 'parse', '{"markdown":"other tenant"}'::jsonb, '{}'::jsonb, NOW() - INTERVAL '2 hours');
    INSERT INTO results (tenant_id, document_id, sample_key, data, engine, created_at)
    VALUES (v_tenant, v_document, 'default', '{"label":"not a parse result"}'::jsonb, '{}'::jsonb, NOW() - INTERVAL '90 minutes');

    INSERT INTO processing_jobs (
        job_id, status, stage, progress, tenant_id, document_ids,
        locked_by, locked_at, attempts, created_at, updated_at
    ) VALUES
        (v_job, 'processing', 'llm', 70, v_tenant, ARRAY[v_document],
         'cap-worker-a', NOW(), 1, NOW(), NOW()),
        (v_unbound, 'processing', 'llm', 70, v_tenant, ARRAY[v_document],
         'cap-worker-b', NOW(), 1, NOW(), NOW()),
        -- 租约早已过期；created_at 最早，claim_next_processing_job 第一次调用就会挑中它
        (v_lost, 'processing', 'llm', 70, v_tenant, ARRAY[v_document],
         'cap-worker-a', NOW() - INTERVAL '1 day', 1, '2000-01-01', NOW() - INTERVAL '1 day');

    -- ---------------------------------------------------------------- B 输入绑定
    -- B1 首次绑定：按 tenant + document 取最新的 parse 结果，别的租户的、非 parse 的、旧的都不选。
    SELECT out_status, out_parse_result_id, out_parse_data INTO v_status, v_bound_id, v_bound_data
    FROM bind_capability_parse_result(v_job, 'cap-worker-a', 1);
    IF v_status <> 'bound' OR v_bound_id <> v_parse
       OR v_bound_data <> '{"markdown":"latest"}'::jsonb THEN
        RAISE EXCEPTION 'B1 首次绑定应按 tenant+document 取最新 ParseResult，实际 % % %', v_status, v_bound_id, v_bound_data;
    END IF;
    IF (SELECT parse_result_id FROM processing_jobs WHERE job_id = v_job) <> v_parse THEN
        RAISE EXCEPTION 'B1 绑定没有固定到 processing_jobs.parse_result_id';
    END IF;

    -- B2 重试只读绑定：文档有了更新的 ParseResult 也不改绑，读回的仍是固定那一份。
    INSERT INTO results (tenant_id, document_id, sample_key, data, engine, created_at)
    VALUES (v_tenant, v_document, 'parse', '{"markdown":"newer"}'::jsonb, '{}'::jsonb, NOW() - INTERVAL '1 hour')
    RETURNING id INTO v_newer_parse;
    SELECT out_status, out_parse_result_id, out_parse_data INTO v_status, v_bound_id, v_bound_data
    FROM bind_capability_parse_result(v_job, 'cap-worker-a', 1);
    IF v_status <> 'bound' OR v_bound_id <> v_parse
       OR v_bound_data <> '{"markdown":"latest"}'::jsonb THEN
        RAISE EXCEPTION 'B2 重试只读绑定，不得改绑到更新的 ParseResult，实际 % %', v_status, v_bound_id;
    END IF;

    -- B3 交卷只接受与绑定一致的输入：更新的 ParseResult、空 id 都是 invalid，什么都不写。
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_capability_job(v_job, 'cap-worker-a', 1, 'ok', NULL, v_data, v_engine, v_newer_parse);
    IF v_status <> 'invalid' OR v_reason <> 'parse_binding_mismatch' THEN
        RAISE EXCEPTION 'B3 与绑定不一致的输入应被拒，实际 %/%', v_status, v_reason;
    END IF;
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_capability_job(v_job, 'cap-worker-a', 1, 'ok', NULL, v_data, v_engine, NULL);
    IF v_status <> 'invalid' OR v_reason <> 'parse_binding_mismatch' THEN
        RAISE EXCEPTION 'B3 不声明输入的成功交卷应被拒，实际 %/%', v_status, v_reason;
    END IF;
    IF (SELECT status FROM processing_jobs WHERE job_id = v_job) <> 'processing'
       OR (SELECT count(*) FROM results WHERE job_id = v_job) <> 0 THEN
        RAISE EXCEPTION 'B3 被拒的交卷改动了 Job 或写入了结果';
    END IF;

    -- B4 未绑定的 Job 不能成功交卷；失败交卷不需要绑定，但同样生效并释放认领。
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_capability_job(v_unbound, 'cap-worker-b', 1, 'ok', NULL, v_data, v_engine, v_parse);
    IF v_status <> 'invalid' OR v_reason <> 'parse_binding_missing' THEN
        RAISE EXCEPTION 'B4 未绑定输入的成功交卷应被拒，实际 %/%', v_status, v_reason;
    END IF;
    IF (SELECT status FROM processing_jobs WHERE job_id = v_unbound) <> 'processing'
       OR (SELECT count(*) FROM results WHERE job_id = v_unbound) <> 0 THEN
        RAISE EXCEPTION 'B4 被拒的交卷改动了 Job 或写入了结果';
    END IF;
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_capability_job(v_unbound, 'cap-worker-b', 1, 'failed', 'parse result missing', NULL, NULL, NULL);
    IF v_status <> 'failed' OR (SELECT status FROM processing_jobs WHERE job_id = v_unbound) <> 'failed' THEN
        RAISE EXCEPTION 'B4 未绑定 Job 的失败交卷应生效，实际 %/%', v_status, v_reason;
    END IF;

    -- B5 与绑定一致的交卷完成：恰好一条 default 结果，挂在本文档上，绑定保留。
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_capability_job(v_job, 'cap-worker-a', 1, 'ok', NULL, v_data, v_engine, v_parse);
    IF v_status <> 'completed' OR v_reason IS NOT NULL THEN
        RAISE EXCEPTION 'B5 与绑定一致的交卷应 completed，实际 %/%', v_status, v_reason;
    END IF;
    SELECT count(*) INTO v_count
    FROM results
    WHERE job_id = v_job AND sample_key = 'default' AND document_id = v_document;
    IF v_count <> 1 THEN
        RAISE EXCEPTION 'B5 期望恰好一条挂在本文档上的 default 结果，实际 % 条', v_count;
    END IF;
    SELECT status, parse_result_id INTO v_status, v_bound_id FROM processing_jobs WHERE job_id = v_job;
    IF v_status <> 'completed' OR v_bound_id <> v_parse THEN
        RAISE EXCEPTION 'B5 交卷后 Job 应 completed 且保留绑定，实际 % %', v_status, v_bound_id;
    END IF;

    -- ---------------------------------------------------------------- R 重放
    SELECT to_jsonb(j) INTO v_job_before FROM processing_jobs j WHERE job_id = v_job;
    SELECT to_jsonb(r) INTO v_result_before FROM results r WHERE job_id = v_job;

    -- R1 响应丢失后重发同一交卷：already_committed，结果与 Job 行逐字节不变。
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_capability_job(v_job, 'cap-worker-a', 1, 'ok', NULL, v_data, v_engine, v_parse);
    IF v_status <> 'already_committed' OR v_reason <> 'existing_artifact' THEN
        RAISE EXCEPTION 'R1 重发同一交卷应 already_committed，实际 %/%', v_status, v_reason;
    END IF;
    -- R2 重发时换了载荷或输入：Job 已完成，仍如实回答已交卷，不写第二份，也不改写第一份。
    SELECT out_status INTO v_status
    FROM commit_capability_job(v_job, 'cap-worker-a', 1, 'ok', NULL, '{"label":"changed"}'::jsonb, v_engine, v_newer_parse);
    IF v_status <> 'already_committed' THEN
        RAISE EXCEPTION 'R2 已完成 Job 的重发应 already_committed，实际 %', v_status;
    END IF;
    -- R3 成功之后再报失败：迟到的失败不得把完成态改标失败。
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_capability_job(v_job, 'cap-worker-a', 1, 'failed', 'late failure', NULL, NULL, NULL);
    IF v_status <> 'stale' OR v_reason <> 'job_not_processing' THEN
        RAISE EXCEPTION 'R3 成功之后的失败应 stale，实际 %/%', v_status, v_reason;
    END IF;
    IF (SELECT to_jsonb(j) FROM processing_jobs j WHERE job_id = v_job) <> v_job_before
       OR (SELECT to_jsonb(r) FROM results r WHERE job_id = v_job) <> v_result_before
       OR (SELECT count(*) FROM results WHERE job_id = v_job) <> 1 THEN
        RAISE EXCEPTION 'R 重放或迟到的失败改写了已提交的结果或 Job';
    END IF;

    -- ---------------------------------------------------------------- L 真实失锁
    -- 租约过期，另一个 worker 经认领 RPC 接管（attempts 1 → 2）。
    v_count := 0;
    LOOP
        PERFORM 1 FROM claim_next_processing_job('cap-worker-b', 1800);
        v_count := v_count + 1;
        EXIT WHEN (SELECT locked_by FROM processing_jobs WHERE job_id = v_lost) = 'cap-worker-b' OR v_count >= 20;
    END LOOP;
    SELECT locked_by, attempts INTO v_worker, v_attempts FROM processing_jobs WHERE job_id = v_lost;
    IF v_worker <> 'cap-worker-b' OR v_attempts <> 2 THEN
        RAISE EXCEPTION 'L 租约过期后应被重新认领，实际 locked_by=% attempts=%', v_worker, v_attempts;
    END IF;
    SELECT to_jsonb(j) INTO v_job_before FROM processing_jobs j WHERE job_id = v_lost;

    -- L1 旧执行者读不到输入。
    SELECT out_status, out_parse_result_id, out_parse_data INTO v_status, v_bound_id, v_bound_data
    FROM bind_capability_parse_result(v_lost, 'cap-worker-a', 1);
    IF v_status <> 'stale_token' OR v_bound_id IS NOT NULL OR v_bound_data IS NOT NULL THEN
        RAISE EXCEPTION 'L1 失效令牌的绑定应 stale_token 且不带回输入，实际 % % %', v_status, v_bound_id, v_bound_data;
    END IF;
    -- L2 旧执行者的成功交卷与失败交卷都被拒：失败也不冒领。
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_capability_job(v_lost, 'cap-worker-a', 1, 'ok', NULL, v_data, v_engine, v_newer_parse);
    IF v_status <> 'stale_token' OR v_reason <> 'claim_ownership_lost' THEN
        RAISE EXCEPTION 'L2 失效令牌的成功交卷应 stale_token，实际 %/%', v_status, v_reason;
    END IF;
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_capability_job(v_lost, 'cap-worker-a', 1, 'failed', 'lost worker failure', NULL, NULL, NULL);
    IF v_status <> 'stale_token' OR v_reason <> 'claim_ownership_lost' THEN
        RAISE EXCEPTION 'L2 失效令牌的失败交卷应 stale_token，实际 %/%', v_status, v_reason;
    END IF;
    IF (SELECT to_jsonb(j) FROM processing_jobs j WHERE job_id = v_lost) <> v_job_before
       OR (SELECT count(*) FROM results WHERE job_id = v_lost) <> 0 THEN
        RAISE EXCEPTION 'L 失效令牌的绑定或交卷改动了 Job 或写入了结果';
    END IF;

    -- L3 新执行者：首次绑定取此刻最新的 ParseResult，然后交卷。
    SELECT out_status, out_parse_result_id INTO v_status, v_bound_id
    FROM bind_capability_parse_result(v_lost, 'cap-worker-b', 2);
    IF v_status <> 'bound' OR v_bound_id <> v_newer_parse THEN
        RAISE EXCEPTION 'L3 新执行者的首次绑定应取此刻最新的 ParseResult，实际 % %', v_status, v_bound_id;
    END IF;
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_capability_job(v_lost, 'cap-worker-b', 2, 'ok', NULL, v_data, v_engine, v_newer_parse);
    IF v_status <> 'completed' THEN
        RAISE EXCEPTION 'L3 新执行者的交卷应 completed，实际 %/%', v_status, v_reason;
    END IF;
    -- L4 旧执行者迟到的重发：如实回答已交卷，不改写新执行者的结果。
    SELECT out_status INTO v_status
    FROM commit_capability_job(v_lost, 'cap-worker-a', 1, 'ok', NULL, '{"label":"late"}'::jsonb, v_engine, v_parse);
    IF v_status <> 'already_committed'
       OR (SELECT count(*) FROM results WHERE job_id = v_lost) <> 1
       OR (SELECT data FROM results WHERE job_id = v_lost) <> v_data THEN
        RAISE EXCEPTION 'L4 旧执行者的重发改写了结果，实际 %', v_status;
    END IF;

    -- ---------------------------------------------------------------- P 权限
    IF has_function_privilege('anon', 'public.bind_capability_parse_result(uuid,text,integer)', 'EXECUTE')
       OR has_function_privilege('authenticated', 'public.bind_capability_parse_result(uuid,text,integer)', 'EXECUTE')
       OR NOT has_function_privilege('service_role', 'public.bind_capability_parse_result(uuid,text,integer)', 'EXECUTE')
       OR has_function_privilege('anon', 'public.commit_capability_job(uuid,text,integer,text,text,jsonb,jsonb,uuid)', 'EXECUTE')
       OR has_function_privilege('authenticated', 'public.commit_capability_job(uuid,text,integer,text,text,jsonb,jsonb,uuid)', 'EXECUTE')
       OR NOT has_function_privilege('service_role', 'public.commit_capability_job(uuid,text,integer,text,text,jsonb,jsonb,uuid)', 'EXECUTE')
       OR EXISTS (SELECT 1 FROM pg_proc WHERE proname = 'commit_capability_job' AND pronargs <> 8)
       OR EXISTS (SELECT 1 FROM pg_proc WHERE proname = 'bind_capability_parse_result' AND pronargs <> 3) THEN
        RAISE EXCEPTION 'P 两个函数必须只对 service_role 开放，且 061 的 7 参签名不得残留';
    END IF;

    RAISE NOTICE 'CAPABILITY COMMIT OK: 输入绑定、真实失锁、重放与权限';
END $$;
ROLLBACK;
