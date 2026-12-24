-- ============================================================
-- MIGRATION 069: 对外角色能执行的函数改成白名单
-- ============================================================
-- 000 的 ALTER DEFAULT PRIVILEGES 把 public 里每个新函数都直接授权给 anon 和 authenticated，
-- PostgREST 又把能执行的函数都变成 /rest/v1/rpc/ 接口。之后的迁移要逐个收回，漏了三种：
--   * 051、053、054、055 只写了 FROM PUBLIC，直接授给 anon / authenticated 的那份还在；
--   * 034 换了 admit_parse_request 的参数，等于新函数，024 收回的权限没有跟过来；
--   * 020 只收回了 claim_next_processing_job 的 anon / authenticated，PUBLIC 的那份还在。
-- 结果是不登录也能调用会改数据的 SECURITY DEFINER 函数。
--
-- 这里一次收回，只留行级权限规则要用的两个；默认授权同时去掉。
-- PUBLIC 的默认执行权是 PostgreSQL 自带的，只能对整个库去掉，会连带影响以后装的扩展，所以不动；
-- 新函数仍要自己写 REVOKE，漏写由 tests/db/test_function_privileges.sql 报错。
-- ============================================================

DO $$
DECLARE
    v_fn RECORD;
BEGIN
    FOR v_fn IN
        SELECT p.oid::regprocedure AS signature,
               has_function_privilege('service_role', p.oid, 'EXECUTE') AS for_service
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
          AND p.prokind IN ('f', 'p')
          AND p.proname NOT IN ('get_current_user_tenant_id', 'get_current_user_role')
          AND NOT EXISTS (SELECT 1 FROM pg_depend d
                          WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e')
    LOOP
        EXECUTE format('REVOKE ALL ON ROUTINE %s FROM PUBLIC, anon, authenticated', v_fn.signature);
        -- 服务端原来能执行的照旧，哪怕当初靠的是 PUBLIC 那一份。
        IF v_fn.for_service THEN
            EXECUTE format('GRANT EXECUTE ON ROUTINE %s TO service_role', v_fn.signature);
        END IF;
    END LOOP;
END $$;

ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM anon, authenticated;

SELECT pg_notify('pgrst', 'reload schema');
