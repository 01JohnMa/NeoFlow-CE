-- 049/050 只影响之后的注册，不改正已经写进 profiles 的租户。
-- 本迁移做一次可重复的检测：
--   * profile 为空、且 app_metadata.tenant_id 指向真实 tenants 行时，填充并记入审计表；
--   * profile 与 app_metadata 都有值但不一致时，只记录，不改数据；
--   * 只有客户端 user_metadata.tenant_id、没有 app_metadata 租户时，只记录，不按客户端值修复。
SET statement_timeout = 0;
SET lock_timeout = 0;
SET row_security = on;

CREATE TABLE IF NOT EXISTS public.tenant_binding_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id uuid NOT NULL,
    profile_tenant_id uuid,
    app_metadata_tenant_id text,
    user_metadata_tenant_id text,
    action text NOT NULL,
    detail text NOT NULL,
    noted_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.tenant_binding_audit ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.tenant_binding_audit FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.tenant_binding_audit TO service_role;

DROP POLICY IF EXISTS "service role reads tenant binding audit" ON public.tenant_binding_audit;
CREATE POLICY "service role reads tenant binding audit" ON public.tenant_binding_audit
    FOR SELECT USING (auth.role() = 'service_role');

DROP POLICY IF EXISTS "super admin reads tenant binding audit" ON public.tenant_binding_audit;
CREATE POLICY "super admin reads tenant binding audit" ON public.tenant_binding_audit
    FOR SELECT USING (get_current_user_role() = 'super_admin');

CREATE OR REPLACE FUNCTION public._uuid_or_null(raw text)
RETURNS uuid
LANGUAGE plpgsql
IMMUTABLE
AS $$
BEGIN
    IF raw IS NULL OR btrim(raw) = '' THEN
        RETURN NULL;
    END IF;
    RETURN btrim(raw)::uuid;
EXCEPTION WHEN invalid_text_representation THEN
    RETURN NULL;
END;
$$;

REVOKE ALL ON FUNCTION public._uuid_or_null(text) FROM PUBLIC;

CREATE OR REPLACE FUNCTION public.audit_profile_tenant_bindings()
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    noted integer := 0;
BEGIN
    INSERT INTO public.tenant_binding_audit (
        user_id, profile_tenant_id, app_metadata_tenant_id, user_metadata_tenant_id, action, detail
    )
    SELECT
        p.id,
        p.tenant_id,
        u.raw_app_meta_data->>'tenant_id',
        u.raw_user_meta_data->>'tenant_id',
        'filled_empty_from_app_metadata',
        'profile tenant was empty; app_metadata tenant_id matches tenants.id'
    FROM public.profiles p
    JOIN auth.users u ON u.id = p.id
    JOIN public.tenants t ON t.id = public._uuid_or_null(u.raw_app_meta_data->>'tenant_id')
    WHERE p.tenant_id IS NULL
      AND NOT EXISTS (
          SELECT 1 FROM public.tenant_binding_audit a
          WHERE a.user_id = p.id
            AND a.action = 'filled_empty_from_app_metadata'
            AND a.app_metadata_tenant_id IS NOT DISTINCT FROM (u.raw_app_meta_data->>'tenant_id')
      );
    GET DIAGNOSTICS noted = ROW_COUNT;

    UPDATE public.profiles p
    SET tenant_id = public._uuid_or_null(u.raw_app_meta_data->>'tenant_id')
    FROM auth.users u
    JOIN public.tenants t ON t.id = public._uuid_or_null(u.raw_app_meta_data->>'tenant_id')
    WHERE p.id = u.id
      AND p.tenant_id IS NULL;

    INSERT INTO public.tenant_binding_audit (
        user_id, profile_tenant_id, app_metadata_tenant_id, user_metadata_tenant_id, action, detail
    )
    SELECT
        p.id,
        p.tenant_id,
        u.raw_app_meta_data->>'tenant_id',
        u.raw_user_meta_data->>'tenant_id',
        'mismatch_left_unchanged',
        'profile tenant and app_metadata tenant differ; not overwritten'
    FROM public.profiles p
    JOIN auth.users u ON u.id = p.id
    WHERE p.tenant_id IS NOT NULL
      AND public._uuid_or_null(u.raw_app_meta_data->>'tenant_id') IS NOT NULL
      AND p.tenant_id IS DISTINCT FROM public._uuid_or_null(u.raw_app_meta_data->>'tenant_id')
      AND NOT EXISTS (
          SELECT 1 FROM public.tenant_binding_audit a
          WHERE a.user_id = p.id
            AND a.action = 'mismatch_left_unchanged'
            AND a.profile_tenant_id IS NOT DISTINCT FROM p.tenant_id
            AND a.app_metadata_tenant_id IS NOT DISTINCT FROM (u.raw_app_meta_data->>'tenant_id')
      );

    INSERT INTO public.tenant_binding_audit (
        user_id, profile_tenant_id, app_metadata_tenant_id, user_metadata_tenant_id, action, detail
    )
    SELECT
        p.id,
        p.tenant_id,
        u.raw_app_meta_data->>'tenant_id',
        u.raw_user_meta_data->>'tenant_id',
        'detected_client_tenant_ignored',
        'user_metadata.tenant_id is present and app_metadata has no tenant; client value was not applied'
    FROM public.profiles p
    JOIN auth.users u ON u.id = p.id
    WHERE public._uuid_or_null(u.raw_user_meta_data->>'tenant_id') IS NOT NULL
      AND public._uuid_or_null(u.raw_app_meta_data->>'tenant_id') IS NULL
      AND NOT EXISTS (
          SELECT 1 FROM public.tenant_binding_audit a
          WHERE a.user_id = p.id
            AND a.action = 'detected_client_tenant_ignored'
            AND a.user_metadata_tenant_id IS NOT DISTINCT FROM (u.raw_user_meta_data->>'tenant_id')
            AND a.profile_tenant_id IS NOT DISTINCT FROM p.tenant_id
      );

    RETURN noted;
END;
$$;

REVOKE ALL ON FUNCTION public.audit_profile_tenant_bindings() FROM PUBLIC;

SELECT public.audit_profile_tenant_bindings();
SELECT '053: empty profiles filled only from a real app_metadata tenant; mismatches recorded' AS message;
