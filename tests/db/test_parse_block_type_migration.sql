-- 056：清除带旧块类型名的已存解析数据。在已迁移的库上执行，整段事务回滚。
-- psql -v migration=<056 迁移文件路径> -v fixture=<fixture 文件路径>
BEGIN;

\i :fixture

-- 迁移前的指纹：保留下来的行必须逐字不变。
CREATE TEMP TABLE _before AS
SELECT 'results' AS tbl, r.id::text AS k, r.data::text AS doc, r.updated_at AS ts FROM results r WHERE r.tenant_id = (SELECT id FROM _fx WHERE name = 'tenant')
UNION ALL SELECT 'qpa', job_id::text, snapshot::text, NULL FROM quality_parse_artifacts WHERE tenant_id = (SELECT id FROM _fx WHERE name = 'tenant')
UNION ALL SELECT 'qea', job_id::text, snapshot::text, NULL FROM quality_extract_artifacts WHERE tenant_id = (SELECT id FROM _fx WHERE name = 'tenant');
CREATE TEMP TABLE _jobs_before AS
SELECT job_id, status, updated_at, parse_result_id FROM processing_jobs WHERE tenant_id = (SELECT id FROM _fx WHERE name = 'tenant');

\i :migration

CREATE FUNCTION pg_temp.fx(n text) RETURNS uuid LANGUAGE sql AS $$ SELECT id FROM _fx WHERE name = n $$;

DO $$
DECLARE
    v_tenant uuid := pg_temp.fx('tenant');
    gone text[] := ARRAY['parse_a', 'parse_c', 'parse_d', 'parse_figure_only', 'parse_formula_only'];
    kept text[] := ARRAY['parse_b', 'parse_z', 'parse_notarray', 'extract_a', 'extract_b', 'extract_z'];
    n text;
BEGIN
    -- 1) 含旧名的解析结果整行删除。
    FOREACH n IN ARRAY gone LOOP
        IF EXISTS (SELECT 1 FROM results WHERE id = pg_temp.fx(n)) THEN RAISE EXCEPTION 'legacy parse result % was not removed', n; END IF;
    END LOOP;
    -- 2) 其余的行（原名解析、pages 不是数组的行、全部抽取结果——包括带旧名字面量的）逐字不变。
    FOREACH n IN ARRAY kept LOOP
        IF NOT EXISTS (SELECT 1 FROM results x JOIN _before b ON b.tbl = 'results' AND b.k = x.id::text
                       WHERE x.id = pg_temp.fx(n) AND x.data::text = b.doc AND x.updated_at = b.ts) THEN
            RAISE EXCEPTION 'row % should have been left untouched', n;
        END IF;
    END LOOP;
    IF (SELECT count(*) FROM results WHERE tenant_id = v_tenant) <> array_length(kept, 1) THEN
        RAISE EXCEPTION 'unexpected results row count: %', (SELECT count(*) FROM results WHERE tenant_id = v_tenant);
    END IF;

    -- 3) job 行一个不少；被清除的解析结果不再被引用，其余绑定不变；status / updated_at 不变。
    IF (SELECT count(*) FROM processing_jobs WHERE tenant_id = v_tenant) <> 5 THEN RAISE EXCEPTION 'job rows were deleted'; END IF;
    IF EXISTS (SELECT 1 FROM processing_jobs p JOIN _jobs_before b USING (job_id)
               WHERE p.status <> b.status OR p.updated_at <> b.updated_at) THEN
        RAISE EXCEPTION 'job status or updated_at changed';
    END IF;
    IF EXISTS (SELECT 1 FROM processing_jobs WHERE job_id IN (pg_temp.fx('jA'), pg_temp.fx('jD'), pg_temp.fx('jC')) AND parse_result_id IS NOT NULL) THEN
        RAISE EXCEPTION 'a job still points at a removed parse result';
    END IF;
    IF (SELECT parse_result_id FROM processing_jobs WHERE job_id = pg_temp.fx('jB')) IS DISTINCT FROM pg_temp.fx('parse_b')
       OR (SELECT parse_result_id FROM processing_jobs WHERE job_id = pg_temp.fx('jZ')) IS DISTINCT FROM pg_temp.fx('parse_z') THEN
        RAISE EXCEPTION 'binding of a kept parse result changed';
    END IF;

    -- 4) 页向量缓存：随被清除的解析结果删除，其余保留。
    IF EXISTS (SELECT 1 FROM document_page_embeddings WHERE parse_result_id = pg_temp.fx('parse_a')) THEN RAISE EXCEPTION 'embedding of a removed parse result remains'; END IF;
    IF NOT EXISTS (SELECT 1 FROM document_page_embeddings WHERE parse_result_id = pg_temp.fx('parse_b')) THEN RAISE EXCEPTION 'embedding of a kept parse result was removed'; END IF;

    -- 5) 质量快照：含旧名的（包括无任务的孤立快照）删除；原名的、解析为 null 的抽取快照保留且逐字不变。
    IF EXISTS (SELECT 1 FROM quality_parse_artifacts WHERE job_id IN (pg_temp.fx('jA'), pg_temp.fx('orphan_old'))) THEN RAISE EXCEPTION 'legacy quality parse snapshot remains'; END IF;
    IF EXISTS (SELECT 1 FROM quality_extract_artifacts WHERE job_id IN (pg_temp.fx('jA'), pg_temp.fx('orphan_old'))) THEN RAISE EXCEPTION 'legacy quality extract snapshot remains'; END IF;
    IF (SELECT count(*) FROM quality_parse_artifacts WHERE tenant_id = v_tenant) <> 2
       OR (SELECT count(*) FROM quality_extract_artifacts WHERE tenant_id = v_tenant) <> 3 THEN
        RAISE EXCEPTION 'unexpected quality snapshot row count';
    END IF;
    IF EXISTS (SELECT 1 FROM _before b
               WHERE b.tbl IN ('qpa', 'qea') AND b.k::uuid IN (pg_temp.fx('jB'), pg_temp.fx('jZ'), pg_temp.fx('orphan_new'))
                 AND NOT EXISTS (SELECT 1 FROM (SELECT 'qpa' AS tbl, job_id::text AS k, snapshot::text AS doc FROM quality_parse_artifacts
                                                UNION ALL SELECT 'qea', job_id::text, snapshot::text FROM quality_extract_artifacts) a
                                 WHERE a.tbl = b.tbl AND a.k = b.k AND a.doc = b.doc)) THEN
        RAISE EXCEPTION 'a kept quality snapshot changed';
    END IF;

    -- 6) 触发器全部恢复启用（'O' = 默认启用），且仍在。
    IF (SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
         WHERE NOT t.tgisinternal AND t.tgenabled <> 'O'
           AND c.relname IN ('results', 'processing_jobs', 'quality_parse_artifacts', 'quality_extract_artifacts')) <> 0 THEN
        RAISE EXCEPTION 'a trigger stayed disabled after the migration';
    END IF;
    IF (SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
         WHERE t.tgname IN ('immutable_quality', 'update_results_updated_at')
           AND c.relname IN ('results', 'quality_parse_artifacts', 'quality_extract_artifacts')) <> 3 THEN
        RAISE EXCEPTION 'expected triggers are missing';
    END IF;

    -- 7) 临时表已清理（迁移不留痕迹在会话里）。
    IF to_regclass('pg_temp.retired_parse_results') IS NOT NULL OR to_regclass('pg_temp.retired_parse_jobs') IS NOT NULL
       OR to_regclass('pg_temp.retired_quality_jobs') IS NOT NULL THEN
        RAISE EXCEPTION 'migration left temp tables behind';
    END IF;
END $$;

-- 8) 迁移后质量快照仍然不可改。
DO $$
BEGIN
    BEGIN
        UPDATE quality_parse_artifacts SET snapshot = '{}'::jsonb;
        RAISE EXCEPTION 'quality snapshot became mutable';
    EXCEPTION WHEN raise_exception THEN
        IF SQLERRM <> 'quality artifact is immutable' THEN RAISE; END IF;
    END;
END $$;

-- 9) 幂等：再跑一次迁移，各表逐行不变。
CREATE TEMP TABLE _after_first AS
SELECT 'results' AS tbl, id::text AS k, data::text AS doc, updated_at AS ts FROM results
UNION ALL SELECT 'qpa', job_id::text, snapshot::text, NULL FROM quality_parse_artifacts
UNION ALL SELECT 'qea', job_id::text, snapshot::text, NULL FROM quality_extract_artifacts
UNION ALL SELECT 'jobs', job_id::text, coalesce(parse_result_id::text, '-'), updated_at FROM processing_jobs
UNION ALL SELECT 'emb', id::text, parse_result_id::text, NULL FROM document_page_embeddings;

\i :migration

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM _after_first a
        FULL JOIN (
            SELECT 'results' AS tbl, id::text AS k, data::text AS doc, updated_at AS ts FROM results
            UNION ALL SELECT 'qpa', job_id::text, snapshot::text, NULL FROM quality_parse_artifacts
            UNION ALL SELECT 'qea', job_id::text, snapshot::text, NULL FROM quality_extract_artifacts
            UNION ALL SELECT 'jobs', job_id::text, coalesce(parse_result_id::text, '-'), updated_at FROM processing_jobs
            UNION ALL SELECT 'emb', id::text, parse_result_id::text, NULL FROM document_page_embeddings
        ) c USING (tbl, k)
        WHERE a.doc IS DISTINCT FROM c.doc OR a.ts IS DISTINCT FROM c.ts
    ) THEN
        RAISE EXCEPTION 'second run of the migration changed rows';
    END IF;
END $$;

ROLLBACK;
