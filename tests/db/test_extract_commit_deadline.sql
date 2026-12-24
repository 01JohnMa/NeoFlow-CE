-- 045 + 047 + 058 叠在一起之后的 Extract 交卷契约。在已迁移的库上执行，整段事务回滚：
--   psql "$NEOFLOW_TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -f tests/db/test_extract_commit_deadline.sql
--
-- 交卷函数的真实层次（缺任何一层都不算数，文件开头先核对）：
--   commit_extract_job（058 用量）→ commit_extract_job_before_usage（047 截止检查）
--   → commit_extract_job_before_quality（028/030 校验）
--
--   D1  截止已过、令牌有效：成功交卷被拒 expired/deadline_exceeded，Job 与结果一行未动
--   D1b 被拒之后同一令牌报失败：照常落 failed
--   D2  截止未到：照常完成（对照，证明 D1 不是因为别的原因被拒）
--   D3  截止已过且令牌失效：按失效令牌处理
--   D4  失效租约：Job 被重新认领后，旧 worker 交卷被拒且不写入，新 worker 才能交卷
--   D5  响应丢失后重发同一交卷：already_committed，回读到的结果与首次逐字节相同
--   D6  首次交卷之后截止时间才过去：重发仍 already_committed，保留的是首次的结果
--   D7  成功交卷之后再报失败：stale，完成态与结果不被改写
--   D8  失败交卷之后再报成功：stale，不写结果
--   D9  045 的质量快照随交卷留存且不可改，重发不产生第二份
--
-- "时间过去"统一用把已存截止时间改到过去来模拟：交卷函数拿 clock_timestamp() 与库里的
-- deadline 比较，改 deadline 与改时钟对它是同一件事。截止时间在持锁等待期间过去的情形
-- 需要两个会话，见 commit_row_lock_holder.sql / commit_row_lock_contender.sql。
BEGIN;

-- 层次核对：缺了任何一层就明确拒绝执行，不拿残缺的函数栈冒充覆盖。
DO $$
BEGIN
    IF to_regprocedure('public.commit_extract_job_before_usage(uuid,text,integer,text,text,jsonb,jsonb)') IS NULL
       OR to_regprocedure('public.commit_extract_job_before_quality(uuid,text,integer,text,text,jsonb,jsonb)') IS NULL THEN
        RAISE EXCEPTION '交卷函数栈不完整：需要 045 与 058 的包装层。本文件只能跑在应用了完整迁移链的库上';
    END IF;
    IF to_regclass('public.quality_extract_artifacts') IS NULL
       OR to_regclass('public.quality_parse_artifacts') IS NULL THEN
        RAISE EXCEPTION '缺少 045 的质量快照表';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'processing_jobs' AND column_name = 'usage'
    ) THEN
        RAISE EXCEPTION '缺少 058 的 processing_jobs.usage';
    END IF;
END $$;

-- 一个已认领、预算已初始化、解析结果已绑定的 Extract Job。预算和绑定都走真实 RPC。
CREATE FUNCTION pg_temp._ready_job(p_tenant uuid, p_doc uuid, p_worker text, p_attempts int)
RETURNS uuid LANGUAGE plpgsql AS $$
DECLARE
    v_job uuid := gen_random_uuid();
    v_status text;
BEGIN
    INSERT INTO processing_jobs (job_id, status, stage, tenant_id, document_ids, locked_by, locked_at, attempts)
    VALUES (v_job, 'processing', 'llm', p_tenant, ARRAY[p_doc], p_worker, NOW(), p_attempts);
    SELECT out_status INTO v_status FROM ensure_extract_budget(v_job, p_worker, p_attempts, 5, 3600);
    IF v_status <> 'initialized' THEN
        RAISE EXCEPTION '预算初始化失败：%', v_status;
    END IF;
    SELECT out_status INTO v_status
    FROM commit_extract_parse_result(v_job, p_worker, p_attempts,
                                     '{"markdown":"source","pages":[]}'::jsonb, '{"name":"mineru"}'::jsonb);
    IF v_status <> 'bound' THEN
        RAISE EXCEPTION '解析结果绑定失败：%', v_status;
    END IF;
    RETURN v_job;
END $$;

CREATE FUNCTION pg_temp._expire(p_job uuid) RETURNS void LANGUAGE sql AS $$
    UPDATE processing_jobs
       SET execution_budget = jsonb_set(execution_budget, '{deadline}',
                                        to_jsonb((NOW() - INTERVAL '1 second')::text))
     WHERE job_id = p_job
$$;

CREATE FUNCTION pg_temp._job_row(p_job uuid) RETURNS jsonb LANGUAGE sql STABLE AS $$
    SELECT to_jsonb(j) FROM processing_jobs j WHERE job_id = p_job
$$;

-- 应用层回读用的查询：按 Job 取 extract 结果，新→旧取一条。
CREATE FUNCTION pg_temp._extract_row(p_job uuid) RETURNS jsonb LANGUAGE sql STABLE AS $$
    SELECT to_jsonb(r) FROM results r
     WHERE r.job_id = p_job AND r.sample_key = 'extract'
     ORDER BY r.created_at DESC, r.id DESC LIMIT 1
$$;

CREATE FUNCTION pg_temp._extract_rows(p_job uuid) RETURNS int LANGUAGE sql STABLE AS $$
    SELECT count(*) FROM results r WHERE r.job_id = p_job AND r.sample_key = 'extract'
$$;

DO $$
DECLARE
    v_tenant uuid;
    v_doc uuid;
    v_job uuid;
    v_completed uuid;
    v_lost uuid;
    v_status text;
    v_reason text;
    v_before jsonb;
    v_first_row jsonb;
    v_snapshot jsonb;
    v_count int;
    v_data jsonb := '{"code":"SYNTHETIC"}'::jsonb;
    v_other jsonb := '{"code":"RETRY"}'::jsonb;
    v_engine jsonb := '{"name":"test-engine","usage":{"input_tokens":10,"output_tokens":5,"model_requests":2}}'::jsonb;
    v_usage jsonb := '{"input_tokens":10,"output_tokens":5,"total_tokens":15,"model_requests":2}'::jsonb;
BEGIN
    INSERT INTO tenants (name, code) VALUES ('extract-commit-deadline', 'extract-commit-deadline')
    RETURNING id INTO v_tenant;
    INSERT INTO documents (file_name, file_path, tenant_id)
    VALUES ('source.pdf', '/tmp/extract-commit-deadline/source.pdf', v_tenant)
    RETURNING id INTO v_doc;

    -- D1 截止已过、令牌有效：成功交卷被拒，什么都不写。
    v_job := pg_temp._ready_job(v_tenant, v_doc, 'w', 1);
    PERFORM pg_temp._expire(v_job);
    v_before := pg_temp._job_row(v_job);
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_extract_job(v_job, 'w', 1, 'ok', NULL, v_data, v_engine);
    IF v_status IS DISTINCT FROM 'expired' OR v_reason IS DISTINCT FROM 'deadline_exceeded' THEN
        RAISE EXCEPTION 'D1 截止已过的成功交卷应被拒，实际 %/%', v_status, v_reason;
    END IF;
    IF pg_temp._job_row(v_job) <> v_before OR pg_temp._extract_rows(v_job) <> 0 THEN
        RAISE EXCEPTION 'D1 被拒的交卷改动了 Job 或写入了结果';
    END IF;
    IF EXISTS (SELECT 1 FROM quality_extract_artifacts WHERE job_id = v_job) THEN
        RAISE EXCEPTION 'D1 被拒的交卷留下了质量快照';
    END IF;

    -- D1b 被拒之后同一令牌报失败：截止检查只管成功交卷，失败照常落地。
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_extract_job(v_job, 'w', 1, 'failed', 'deadline_exceeded: commit', NULL, v_engine);
    IF v_status <> 'failed' OR NOT EXISTS (
        SELECT 1 FROM processing_jobs
         WHERE job_id = v_job AND status = 'failed' AND error = 'deadline_exceeded: commit' AND usage = v_usage
    ) THEN
        RAISE EXCEPTION 'D1b 截止之后的失败交卷没有落地，实际 %/%', v_status, v_reason;
    END IF;
    IF pg_temp._extract_rows(v_job) <> 0 THEN
        RAISE EXCEPTION 'D1b 失败交卷写入了结果';
    END IF;

    -- D2 截止未到：照常完成。
    v_job := pg_temp._ready_job(v_tenant, v_doc, 'w', 1);
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_extract_job(v_job, 'w', 1, 'ok', NULL, v_data, v_engine);
    IF v_status <> 'completed' OR v_reason IS NOT NULL THEN
        RAISE EXCEPTION 'D2 截止未到的交卷应完成，实际 %/%', v_status, v_reason;
    END IF;
    IF pg_temp._extract_rows(v_job) <> 1
       OR pg_temp._extract_row(v_job)->'data' <> v_data
       OR pg_temp._extract_row(v_job)->'engine' <> v_engine
       OR NOT EXISTS (SELECT 1 FROM processing_jobs WHERE job_id = v_job AND status = 'completed' AND usage = v_usage) THEN
        RAISE EXCEPTION 'D2 完成的交卷没有落库结果或用量';
    END IF;
    v_completed := v_job;

    -- D3 截止已过且令牌失效：先按失效令牌拒绝，不报 expired。
    v_job := pg_temp._ready_job(v_tenant, v_doc, 'w', 1);
    PERFORM pg_temp._expire(v_job);
    v_before := pg_temp._job_row(v_job);
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_extract_job(v_job, 'someone-else', 1, 'ok', NULL, v_data, v_engine);
    IF v_status IS DISTINCT FROM 'stale_token' OR v_reason IS DISTINCT FROM 'claim_ownership_lost' THEN
        RAISE EXCEPTION 'D3 截止已过且令牌失效应按失效令牌处理，实际 %/%', v_status, v_reason;
    END IF;
    IF pg_temp._job_row(v_job) <> v_before OR pg_temp._extract_rows(v_job) <> 0 THEN
        RAISE EXCEPTION 'D3 失效令牌的交卷改动了 Job 或写入了结果';
    END IF;

    -- D4 失效租约：租约过期后 Job 被另一个 worker 重新认领，旧 worker 的交卷不得生效。
    v_job := pg_temp._ready_job(v_tenant, v_doc, 'w', 1);
    UPDATE processing_jobs SET locked_by = 'w2', attempts = 2, locked_at = NOW() WHERE job_id = v_job;
    v_before := pg_temp._job_row(v_job);
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_extract_job(v_job, 'w', 1, 'ok', NULL, v_other, v_engine);
    IF v_status IS DISTINCT FROM 'stale_token' OR v_reason IS DISTINCT FROM 'claim_ownership_lost' THEN
        RAISE EXCEPTION 'D4 旧 worker 的交卷应按失效令牌拒绝，实际 %/%', v_status, v_reason;
    END IF;
    SELECT out_status INTO v_status FROM commit_extract_job(v_job, 'w2', 1, 'ok', NULL, v_other, v_engine);
    IF v_status <> 'stale_token' THEN
        RAISE EXCEPTION 'D4 attempt 不符的交卷应按失效令牌拒绝，实际 %', v_status;
    END IF;
    IF pg_temp._job_row(v_job) <> v_before OR pg_temp._extract_rows(v_job) <> 0 THEN
        RAISE EXCEPTION 'D4 失效租约期间的交卷改动了 Job 或写入了结果';
    END IF;
    SELECT out_status INTO v_status FROM commit_extract_job(v_job, 'w2', 2, 'ok', NULL, v_data, v_engine);
    IF v_status <> 'completed' OR pg_temp._extract_row(v_job)->'data' <> v_data THEN
        RAISE EXCEPTION 'D4 新 worker 的交卷没有生效，实际 %', v_status;
    END IF;

    -- D5 响应丢失：交卷已生效，调用方没拿到返回值。回读必须看得到它，重发不得改写。
    v_job := pg_temp._ready_job(v_tenant, v_doc, 'w', 1);
    PERFORM commit_extract_job(v_job, 'w', 1, 'ok', NULL, v_data, v_engine);
    SELECT status INTO v_status FROM processing_jobs WHERE job_id = v_job;
    v_first_row := pg_temp._extract_row(v_job);
    IF v_status <> 'completed' OR v_first_row IS NULL OR v_first_row->'data' <> v_data
       OR pg_temp._extract_rows(v_job) <> 1 THEN
        RAISE EXCEPTION 'D5 交卷生效后回读不到唯一的结果：status=% rows=%', v_status, pg_temp._extract_rows(v_job);
    END IF;
    v_before := pg_temp._job_row(v_job);
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_extract_job(v_job, 'w', 1, 'ok', NULL, v_data, v_engine);
    IF v_status IS DISTINCT FROM 'already_committed' OR v_reason IS DISTINCT FROM 'existing_artifact' THEN
        RAISE EXCEPTION 'D5 重发同一交卷应 already_committed，实际 %/%', v_status, v_reason;
    END IF;
    IF pg_temp._extract_row(v_job) <> v_first_row OR pg_temp._extract_rows(v_job) <> 1
       OR pg_temp._job_row(v_job) <> v_before THEN
        RAISE EXCEPTION 'D5 重发改写了已提交的结果或 Job';
    END IF;
    v_lost := v_job;

    -- D6 首次交卷之后截止时间才过去：重发仍能确认成功，保留的是首次的结果（载荷与令牌都不同也不覆盖）。
    PERFORM pg_temp._expire(v_lost);
    v_before := pg_temp._job_row(v_lost);
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_extract_job(v_lost, 'w', 1, 'ok', NULL, v_other, v_engine);
    IF v_status IS DISTINCT FROM 'already_committed' THEN
        RAISE EXCEPTION 'D6 截止过去之后重发应仍 already_committed，实际 %/%', v_status, v_reason;
    END IF;
    SELECT out_status INTO v_status
    FROM commit_extract_job(v_lost, 'departed-worker', 7, 'ok', NULL, v_other, v_engine);
    IF v_status IS DISTINCT FROM 'already_committed'
       OR pg_temp._extract_row(v_lost) <> v_first_row OR pg_temp._job_row(v_lost) <> v_before THEN
        RAISE EXCEPTION 'D6 截止过去之后的重发改写了结果或 Job，实际 %', v_status;
    END IF;

    -- D7 成功交卷之后再报失败：迟到的失败不得改写完成态。
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_extract_job(v_lost, 'w', 1, 'failed', 'late failure', NULL);
    IF v_status IS DISTINCT FROM 'stale' OR v_reason IS DISTINCT FROM 'job_not_processing'
       OR pg_temp._job_row(v_lost) <> v_before OR pg_temp._extract_row(v_lost) <> v_first_row THEN
        RAISE EXCEPTION 'D7 成功之后的失败交卷改写了 Job，实际 %/%', v_status, v_reason;
    END IF;

    -- D8 失败交卷之后再报成功：不写结果，失败态不变。
    v_job := pg_temp._ready_job(v_tenant, v_doc, 'w', 1);
    SELECT out_status INTO v_status FROM commit_extract_job(v_job, 'w', 1, 'failed', 'boom', NULL, v_engine);
    v_before := pg_temp._job_row(v_job);
    SELECT out_status, out_reason INTO v_status, v_reason
    FROM commit_extract_job(v_job, 'w', 1, 'ok', NULL, v_data, v_engine);
    IF v_status IS DISTINCT FROM 'stale' OR v_reason IS DISTINCT FROM 'job_not_processing'
       OR pg_temp._job_row(v_job) <> v_before OR pg_temp._extract_rows(v_job) <> 0
       OR EXISTS (SELECT 1 FROM quality_extract_artifacts WHERE job_id = v_job) THEN
        RAISE EXCEPTION 'D8 失败之后的成功交卷写了结果或改动了 Job，实际 %/%', v_status, v_reason;
    END IF;

    -- D9 045 的质量快照：成功交卷留存解析与抽取两份快照，标明可信执行且与存储一致。
    SELECT snapshot INTO v_snapshot FROM quality_extract_artifacts WHERE job_id = v_completed;
    IF v_snapshot IS NULL
       OR v_snapshot->>'trusted_execution' <> 'true'
       OR v_snapshot->'result'->>'storage_consistent' <> 'true'
       OR v_snapshot->'result'->'data' <> v_data
       OR v_snapshot->'job'->>'job_id' <> v_completed::text
       OR v_snapshot->'parse' IS DISTINCT FROM (
              SELECT snapshot FROM quality_parse_artifacts WHERE job_id = v_completed) THEN
        RAISE EXCEPTION 'D9 成功交卷没有留下完整、一致的质量快照：%', v_snapshot;
    END IF;
    BEGIN
        UPDATE quality_extract_artifacts SET snapshot = '{}'::jsonb WHERE job_id = v_completed;
        RAISE EXCEPTION 'D9 质量快照被改写了';
    EXCEPTION WHEN raise_exception THEN
        IF SQLERRM <> 'quality artifact is immutable' THEN
            RAISE;
        END IF;
    END;
    -- 重发不产生第二份；被拒与失败的交卷没有抽取快照。
    SELECT count(*) INTO v_count FROM quality_extract_artifacts
     WHERE job_id IN (v_completed, v_lost);
    IF v_count <> 2 OR EXISTS (
        SELECT 1 FROM quality_extract_artifacts a JOIN processing_jobs j ON j.job_id = a.job_id
         WHERE j.tenant_id = v_tenant AND j.status <> 'completed') THEN
        RAISE EXCEPTION 'D9 质量快照的份数不对：%', v_count;
    END IF;

    RAISE NOTICE 'EXTRACT COMMIT DEADLINE OK: 过期交卷、失效租约、重复交卷、响应丢失回读、质量快照';
END $$;

ROLLBACK;
