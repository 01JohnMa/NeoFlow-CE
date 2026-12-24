-- 对外的两个角色能执行哪些函数，只认这里的白名单。
-- anon 是网页里公开的身份，不带 key 也是它；PostgREST 会把 public 里能执行的函数都变成接口。
\set ON_ERROR_STOP on

DO $$
DECLARE
    v_exposed TEXT;
BEGIN
    SELECT string_agg(p.oid::regprocedure::TEXT, ', ' ORDER BY p.proname) INTO v_exposed
    FROM pg_proc p
    JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'public'
      AND (has_function_privilege('anon', p.oid, 'EXECUTE')
           OR has_function_privilege('authenticated', p.oid, 'EXECUTE'))
      -- 行级权限规则以查询者的身份调用这两个，收回后登录用户什么都读不到。
      AND p.proname NOT IN ('get_current_user_tenant_id', 'get_current_user_role')
      AND NOT EXISTS (SELECT 1 FROM pg_depend d
                      WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e');
    IF v_exposed IS NOT NULL THEN
        RAISE EXCEPTION '这些函数对外开着，新函数要写 REVOKE ... FROM PUBLIC, anon, authenticated: %', v_exposed;
    END IF;

    IF NOT has_function_privilege('authenticated', 'public.get_current_user_tenant_id()', 'EXECUTE')
       OR NOT has_function_privilege('authenticated', 'public.get_current_user_role()', 'EXECUTE') THEN
        RAISE EXCEPTION '行级权限规则用的函数被收回了';
    END IF;
    IF NOT has_function_privilege('service_role',
           'public.admit_parse_request(uuid,uuid,boolean,uuid[],jsonb,text,text,text,integer,integer,uuid)', 'EXECUTE')
       OR NOT has_function_privilege('service_role', 'public.claim_next_processing_job(text,integer)', 'EXECUTE')
       OR NOT has_function_privilege('service_role', 'public.audit_profile_tenant_bindings()', 'EXECUTE') THEN
        RAISE EXCEPTION '服务端自己的执行权被误收';
    END IF;
END $$;

-- 登录用户照常能按规则读表。门禁库没有 GoTrue，auth 模式的使用权在这里临时补上。
BEGIN;
GRANT USAGE ON SCHEMA auth TO authenticated;
SET LOCAL ROLE authenticated;
SELECT count(*) FROM public.documents;
ROLLBACK;
