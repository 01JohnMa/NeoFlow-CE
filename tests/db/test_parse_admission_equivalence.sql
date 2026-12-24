-- 改写 admit_parse_request 不得改变"只有 parse 请求行"时的受理行为。
-- 同一事务里用两套互不相干的数据，把同一串受理步骤分别交给上一版定义
-- （admit_parse_request_previous）和当前定义，逐步比较受理结果，最后比较落库行数。
-- 当前定义的结果还要逐步符合期望，避免两边同样出错时"相等"蒙混过关。
--
-- 用法（整段事务回滚）：
--   sh tests/db/previous_function.sh supabase/migrations/057_idempotency_records_and_retention.sql \
--       admit_parse_request admit_parse_request_previous > previous.sql
--   psql "$NEOFLOW_TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -v previous=previous.sql -f 本文件
--
-- 对照取 057：capability 条件改写（059）之前最后一次定义这个函数的迁移。
BEGIN;

\i :previous

-- 两个函数名当作参数，调用方式保持一致。
CREATE FUNCTION pg_temp._admit(
    p_function text, p_tenant uuid, p_user uuid, p_docs uuid[], p_spec jsonb,
    p_key text, p_fingerprint text, p_max_files int
) RETURNS TABLE (status text, reason text, job_count int, request_id uuid)
LANGUAGE plpgsql AS $$
DECLARE
    r record;
BEGIN
    EXECUTE format(
        'SELECT * FROM %I(%L, %L, false, %L, %L, %L, %L, %L, %s, 30, NULL::uuid)',
        p_function, p_tenant, p_user, p_docs, p_spec, p_key, p_fingerprint, 't', p_max_files
    ) INTO r;
    status := r.out_status;
    reason := r.out_reason;
    job_count := COALESCE(cardinality(r.out_job_ids), 0);
    request_id := r.out_request_id;
    RETURN NEXT;
END $$;

CREATE TEMP TABLE _first (side text PRIMARY KEY, tenant_id uuid NOT NULL, request_id uuid NOT NULL) ON COMMIT DROP;
CREATE TEMP TABLE _equivalence (side text, step text, status text, reason text, job_count int, request_id uuid) ON COMMIT DROP;

DO $$
DECLARE
    v_function text;
    v_tenant uuid;
    v_user uuid;
    v_other uuid;
    v_a uuid;
    v_b uuid;
    v_c uuid;
    r record;
    v_spec1 jsonb := '{"capability":"parse","spec_version":"1","input_selection":{},'
                      '"effective_params":{"parse_mode":"pipeline"},"policy_version":"t"}'::jsonb;
    v_spec2 jsonb := '{"capability":"parse","spec_version":"1","input_selection":{},'
                      '"effective_params":{"parse_mode":"vlm"},"policy_version":"t"}'::jsonb;
    v_spec3 jsonb := '{"capability":"parse","spec_version":"1","input_selection":{},'
                      '"effective_params":{"parse_mode":"pipeline"},"policy_version":"t2"}'::jsonb;
BEGIN
    FOREACH v_function IN ARRAY ARRAY['admit_parse_request_previous', 'admit_parse_request'] LOOP
        INSERT INTO tenants (name, code)
        VALUES ('admission-equivalence', 'admission-equivalence-' || v_function)
        RETURNING id INTO v_tenant;
        v_user := gen_random_uuid();
        v_other := gen_random_uuid();
        INSERT INTO documents (file_name, file_path, tenant_id, user_id)
        VALUES ('a.pdf', '/tmp/admission-equivalence/a.pdf', v_tenant, v_user) RETURNING id INTO v_a;
        INSERT INTO documents (file_name, file_path, tenant_id, user_id)
        VALUES ('b.pdf', '/tmp/admission-equivalence/b.pdf', v_tenant, v_user) RETURNING id INTO v_b;
        INSERT INTO documents (file_name, file_path, tenant_id, user_id)
        VALUES ('c.pdf', '/tmp/admission-equivalence/c.pdf', v_tenant, v_user) RETURNING id INTO v_c;

        -- S1 新受理：两个文档两个 Job
        SELECT * INTO r FROM pg_temp._admit(v_function, v_tenant, v_user, ARRAY[v_a, v_b], v_spec1, 'K1', 'fp1', 50);
        INSERT INTO _first VALUES (v_function, v_tenant, r.request_id);
        INSERT INTO _equivalence VALUES (v_function, 'S1', r.status, r.reason, r.job_count, r.request_id);

        -- S2 同 Key 同指纹：幂等重放
        SELECT * INTO r FROM pg_temp._admit(v_function, v_tenant, v_user, ARRAY[v_a, v_b], v_spec1, 'K1', 'fp1', 50);
        INSERT INTO _equivalence VALUES (v_function, 'S2', r.status, r.reason, r.job_count, r.request_id);
        -- S3 同 Key 不同指纹：冲突
        SELECT * INTO r FROM pg_temp._admit(v_function, v_tenant, v_user, ARRAY[v_a, v_b], v_spec2, 'K1', 'fp2', 50);
        INSERT INTO _equivalence VALUES (v_function, 'S3', r.status, r.reason, r.job_count, r.request_id);
        -- S4 新 Key 命中活动复用：落一条别名
        SELECT * INTO r FROM pg_temp._admit(v_function, v_tenant, v_user, ARRAY[v_a, v_b], v_spec1, 'K2', 'fp1', 50);
        INSERT INTO _equivalence VALUES (v_function, 'S4', r.status, r.reason, r.job_count, r.request_id);
        -- S5 别名重放
        SELECT * INTO r FROM pg_temp._admit(v_function, v_tenant, v_user, ARRAY[v_a, v_b], v_spec1, 'K2', 'fp1', 50);
        INSERT INTO _equivalence VALUES (v_function, 'S5', r.status, r.reason, r.job_count, r.request_id);
        -- S6 意图相同但冻结规格不同（策略版本变了）：不得复用
        SELECT * INTO r FROM pg_temp._admit(v_function, v_tenant, v_user, ARRAY[v_a, v_b], v_spec3, 'K3', 'fp1', 50);
        INSERT INTO _equivalence VALUES (v_function, 'S6', r.status, r.reason, r.job_count, r.request_id);
        -- S7 子集重叠：冲突
        SELECT * INTO r FROM pg_temp._admit(v_function, v_tenant, v_user, ARRAY[v_b], v_spec1, NULL, 'fp1', 50);
        INSERT INTO _equivalence VALUES (v_function, 'S7', r.status, r.reason, r.job_count, r.request_id);
        -- S8 不重叠的文档：新受理
        SELECT * INTO r FROM pg_temp._admit(v_function, v_tenant, v_user, ARRAY[v_c], v_spec1, NULL, 'fp3', 50);
        INSERT INTO _equivalence VALUES (v_function, 'S8', r.status, r.reason, r.job_count, r.request_id);
        -- S9 非所有者：资源不可见
        SELECT * INTO r FROM pg_temp._admit(v_function, v_tenant, v_other, ARRAY[v_c], v_spec1, NULL, 'fp4', 50);
        INSERT INTO _equivalence VALUES (v_function, 'S9', r.status, r.reason, r.job_count, r.request_id);
        -- S10 单次文件数上限先于幂等键判定
        SELECT * INTO r FROM pg_temp._admit(v_function, v_tenant, v_user, ARRAY[v_a, v_b], v_spec1, 'K1', 'fp1', 1);
        INSERT INTO _equivalence VALUES (v_function, 'S10', r.status, r.reason, r.job_count, r.request_id);

        -- 第一个请求的 Job 结束后，别名仍能找回它的 Job
        UPDATE processing_jobs SET status = 'completed', stage = 'completed'
         WHERE tenant_id = v_tenant AND document_ids && ARRAY[v_a, v_b] AND status = 'queued';
        SELECT * INTO r FROM pg_temp._admit(v_function, v_tenant, v_user, ARRAY[v_a, v_b], v_spec1, 'K2', 'fp1', 50);
        INSERT INTO _equivalence VALUES (v_function, 'S11', r.status, r.reason, r.job_count, r.request_id);

        -- 所有请求记录都超过 24 小时：过期的 Key 被释放，同 Key 不同内容可以重新受理
        UPDATE job_requests SET created_at = NOW() - INTERVAL '25 hours' WHERE tenant_id = v_tenant;
        SELECT * INTO r FROM pg_temp._admit(v_function, v_tenant, v_user, ARRAY[v_a, v_b], v_spec1, 'K1', 'fp2', 50);
        INSERT INTO _equivalence VALUES (v_function, 'S12', r.status, r.reason, r.job_count, r.request_id);
        -- 过期的别名 Key 同样被释放：不再重放第一个请求，而是命中上一步新建的活动请求（同一意图）
        SELECT * INTO r FROM pg_temp._admit(v_function, v_tenant, v_user, ARRAY[v_a, v_b], v_spec1, 'K2', 'fp2', 50);
        INSERT INTO _equivalence VALUES (v_function, 'S13', r.status, r.reason, r.job_count, r.request_id);
    END LOOP;
END $$;

-- request_id 在两侧是不同的 UUID，按它与本侧"第一个请求"的关系归类后再比。
CREATE TEMP TABLE _kinds ON COMMIT DROP AS
SELECT e.side, e.step, e.status, e.reason, e.job_count,
       CASE WHEN e.request_id IS NULL THEN 'none'
            WHEN e.request_id = f.request_id THEN 'first'
            WHEN e.status = 'ok' THEN 'new'
            ELSE 'other' END AS request_kind
FROM _equivalence e JOIN _first f USING (side);

-- 既有 Parse 行为的期望。request_kind：none 没有请求 / first 第一个请求 / new 本次新建 / other 别的请求
CREATE TEMP TABLE _expected (
    step text PRIMARY KEY, status text, reason text, job_count int, request_kind text
) ON COMMIT DROP;
INSERT INTO _expected VALUES
    ('S1',  'ok',              NULL,                                   2, 'first'),
    ('S2',  'reused',          'idempotent_replay',                    2, 'first'),
    ('S3',  'conflict',        'idempotency_key_reused_with_different_request', 0, 'first'),
    ('S4',  'reused',          'active_request_reused',                2, 'first'),
    ('S5',  'reused',          'idempotent_replay',                    2, 'first'),
    ('S6',  'conflict',        'input_overlaps_active_request',        0, 'first'),
    ('S7',  'conflict',        'input_overlaps_active_request',        0, 'first'),
    ('S8',  'ok',              NULL,                                   1, 'new'),
    ('S9',  'not_found',       'document_unavailable',                 0, 'none'),
    ('S10', 'limit_exceeded',  'max_files_per_request',                0, 'none'),
    ('S11', 'reused',          'idempotent_replay',                    2, 'first'),
    ('S12', 'ok',              NULL,                                   2, 'new'),
    ('S13', 'reused',          'active_request_reused',                2, 'other');

DO $$
DECLARE
    v_steps int;
    v_rows int;
    v_detail text;
BEGIN
    -- 每一步两边各一条，且步骤数与期望一致（防止空跑）。
    SELECT count(DISTINCT step), count(*) INTO v_steps, v_rows FROM _equivalence;
    IF v_steps <> (SELECT count(*) FROM _expected) OR v_rows <> 2 * v_steps THEN
        RAISE EXCEPTION '受理等价性用例没有跑全：% 步 / % 行', v_steps, v_rows;
    END IF;

    -- 1) 当前定义逐步符合既有 Parse 行为
    SELECT string_agg(format('%s 实际 %s/%s/%s/%s，期望 %s/%s/%s/%s',
                             k.step, k.status, coalesce(k.reason, '-'), k.job_count, k.request_kind,
                             x.status, coalesce(x.reason, '-'), x.job_count, x.request_kind), '; ')
      INTO v_detail
      FROM _kinds k JOIN _expected x USING (step)
     WHERE k.side = 'admit_parse_request'
       AND (k.status, k.reason, k.job_count, k.request_kind)
           IS DISTINCT FROM (x.status, x.reason, x.job_count, x.request_kind);
    IF v_detail IS NOT NULL THEN
        RAISE EXCEPTION 'admit_parse_request 偏离既有 Parse 受理行为：%', v_detail;
    END IF;

    -- 2) 上一版定义与当前定义逐步一致
    SELECT string_agg(format('%s 改写前 %s/%s/%s/%s，改写后 %s/%s/%s/%s',
                             p.step, p.status, coalesce(p.reason, '-'), p.job_count, p.request_kind,
                             c.status, coalesce(c.reason, '-'), c.job_count, c.request_kind), '; ')
      INTO v_detail
      FROM _kinds p JOIN _kinds c USING (step)
     WHERE p.side = 'admit_parse_request_previous' AND c.side = 'admit_parse_request'
       AND (p.status, p.reason, p.job_count, p.request_kind)
           IS DISTINCT FROM (c.status, c.reason, c.job_count, c.request_kind);
    IF v_detail IS NOT NULL THEN
        RAISE EXCEPTION 'admit_parse_request 改写改变了只有 parse 请求行时的行为：%', v_detail;
    END IF;

    -- 3) 落库行数：两边一致，且符合期望
    CREATE TEMP TABLE _effects ON COMMIT DROP AS
    SELECT f.side,
           (SELECT count(*) FROM job_requests WHERE tenant_id = f.tenant_id) AS request_rows,
           (SELECT count(*) FROM job_requests
             WHERE tenant_id = f.tenant_id AND reused_from_request_id IS NOT NULL) AS alias_rows,
           (SELECT count(*) FROM job_requests
             WHERE tenant_id = f.tenant_id AND idempotency_key IS NOT NULL) AS keyed_rows,
           (SELECT count(*) FROM processing_jobs WHERE tenant_id = f.tenant_id) AS job_rows,
           (SELECT count(*) FROM processing_jobs j WHERE j.tenant_id = f.tenant_id
              AND NOT EXISTS (SELECT 1 FROM job_requests jr WHERE jr.request_id = j.request_id)) AS orphan_jobs
    FROM _first f;
    IF (SELECT count(*) FROM _effects) <> 2
       OR (SELECT array_agg((request_rows, alias_rows, keyed_rows, job_rows, orphan_jobs)::text ORDER BY side)
             FROM _effects) IS DISTINCT FROM
          ARRAY['(5,2,2,5,0)', '(5,2,2,5,0)']::text[] THEN
        RAISE EXCEPTION '受理落库行数不一致或偏离期望：%', (SELECT string_agg(side || '=' || row(request_rows, alias_rows, keyed_rows, job_rows, orphan_jobs)::text, ' ') FROM _effects);
    END IF;

    RAISE NOTICE 'PARSE ADMISSION EQUIVALENCE OK: % 步受理结果与 057 定义一致，且符合既有 Parse 行为', v_steps;
END $$;

ROLLBACK;
