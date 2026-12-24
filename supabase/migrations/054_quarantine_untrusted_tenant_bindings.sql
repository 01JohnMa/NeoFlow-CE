-- 冲突的租户绑定，以及已经写进 profile、但只能追溯到客户端 user_metadata 的绑定，
-- 不再继续当作有效授权。隔离：清空租户、降为 user、置 access_quarantined。
-- 管理员确认前，API 看到该标志必须拒绝登录。
-- 审计表只给 service_role 读取。超管走的是 authenticated，没有表权限，
-- 因此删掉无法生效的超管策略，避免看起来像已经授权。
SET statement_timeout = 0;
SET lock_timeout = 0;
SET row_security = on;

ALTER TABLE public.profiles
    ADD COLUMN IF NOT EXISTS access_quarantined boolean NOT NULL DEFAULT false;

DROP POLICY IF EXISTS "super admin reads tenant binding audit" ON public.tenant_binding_audit;

CREATE OR REPLACE FUNCTION public.quarantine_untrusted_tenant_bindings()
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    n integer;
    affected integer := 0;
BEGIN
    INSERT INTO public.tenant_binding_audit (
        user_id, profile_tenant_id, app_metadata_tenant_id, user_metadata_tenant_id, action, detail
    )
    SELECT
        p.id,
        p.tenant_id,
        u.raw_app_meta_data->>'tenant_id',
        u.raw_user_meta_data->>'tenant_id',
        'quarantined',
        'profile tenant conflicts with app_metadata; access removed until an admin confirms'
    FROM public.profiles p
    JOIN auth.users u ON u.id = p.id
    WHERE p.access_quarantined IS NOT TRUE
      AND p.tenant_id IS NOT NULL
      AND public._uuid_or_null(u.raw_app_meta_data->>'tenant_id') IS NOT NULL
      AND p.tenant_id IS DISTINCT FROM public._uuid_or_null(u.raw_app_meta_data->>'tenant_id')
      AND NOT EXISTS (
          SELECT 1 FROM public.tenant_binding_audit a
          WHERE a.user_id = p.id
            AND a.action = 'quarantined'
            AND a.profile_tenant_id IS NOT DISTINCT FROM p.tenant_id
            AND a.app_metadata_tenant_id IS NOT DISTINCT FROM (u.raw_app_meta_data->>'tenant_id')
      );

    UPDATE public.profiles p
    SET access_quarantined = true,
        tenant_id = NULL,
        role = 'user'
    FROM auth.users u
    WHERE p.id = u.id
      AND p.access_quarantined IS NOT TRUE
      AND p.tenant_id IS NOT NULL
      AND public._uuid_or_null(u.raw_app_meta_data->>'tenant_id') IS NOT NULL
      AND p.tenant_id IS DISTINCT FROM public._uuid_or_null(u.raw_app_meta_data->>'tenant_id');
    GET DIAGNOSTICS n = ROW_COUNT;
    affected := affected + n;

    INSERT INTO public.tenant_binding_audit (
        user_id, profile_tenant_id, app_metadata_tenant_id, user_metadata_tenant_id, action, detail
    )
    SELECT
        p.id,
        p.tenant_id,
        u.raw_app_meta_data->>'tenant_id',
        u.raw_user_meta_data->>'tenant_id',
        'quarantined',
        'profile tenant was only attributable to client user_metadata; access removed until an admin confirms'
    FROM public.profiles p
    JOIN auth.users u ON u.id = p.id
    WHERE p.access_quarantined IS NOT TRUE
      AND p.tenant_id IS NOT NULL
      AND public._uuid_or_null(u.raw_app_meta_data->>'tenant_id') IS NULL
      AND public._uuid_or_null(u.raw_user_meta_data->>'tenant_id') IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM public.tenant_binding_audit a
          WHERE a.user_id = p.id
            AND a.action = 'quarantined'
            AND a.profile_tenant_id IS NOT DISTINCT FROM p.tenant_id
            AND a.user_metadata_tenant_id IS NOT DISTINCT FROM (u.raw_user_meta_data->>'tenant_id')
      );

    UPDATE public.profiles p
    SET access_quarantined = true,
        tenant_id = NULL,
        role = 'user'
    FROM auth.users u
    WHERE p.id = u.id
      AND p.access_quarantined IS NOT TRUE
      AND p.tenant_id IS NOT NULL
      AND public._uuid_or_null(u.raw_app_meta_data->>'tenant_id') IS NULL
      AND public._uuid_or_null(u.raw_user_meta_data->>'tenant_id') IS NOT NULL;
    GET DIAGNOSTICS n = ROW_COUNT;
    affected := affected + n;
    RETURN affected;
END;
$$;

REVOKE ALL ON FUNCTION public.quarantine_untrusted_tenant_bindings() FROM PUBLIC;

SELECT public.quarantine_untrusted_tenant_bindings();
SELECT '054: conflicting and client-only tenant bindings are quarantined; audit is service_role only' AS message;
