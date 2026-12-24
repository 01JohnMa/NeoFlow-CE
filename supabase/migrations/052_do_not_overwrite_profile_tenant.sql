-- 050 会在 app_metadata 任何更新时，用其中可能陈旧的 tenant_id 覆盖 profiles.tenant_id。
-- 停用用户、或管理员已经用 service role 改过租户之后，登录刷新不该把旧租户写回去。
-- 现在只在两件事同时成立时填充：profile 租户仍为空，且这次更新真正改了 app_metadata.tenant_id。
-- 已有租户一律不覆盖。仍然不读 user_metadata.tenant_id。
SET statement_timeout = 0;
SET lock_timeout = 0;
SET row_security = on;

CREATE OR REPLACE FUNCTION public.sync_profile_tenant_from_app_metadata()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    v_tenant_id UUID;
    old_tenant text;
    new_tenant text;
BEGIN
    old_tenant := NULLIF(OLD.raw_app_meta_data->>'tenant_id', '');
    new_tenant := NULLIF(NEW.raw_app_meta_data->>'tenant_id', '');
    IF new_tenant IS NOT DISTINCT FROM old_tenant THEN
        RETURN NEW;
    END IF;
    BEGIN
        v_tenant_id := new_tenant::UUID;
    EXCEPTION WHEN invalid_text_representation THEN
        RETURN NEW;
    END;
    IF v_tenant_id IS NULL THEN
        RETURN NEW;
    END IF;
    UPDATE public.profiles
    SET tenant_id = v_tenant_id
    WHERE id = NEW.id
      AND tenant_id IS NULL;
    RETURN NEW;
END;
$$;

REVOKE ALL ON FUNCTION public.sync_profile_tenant_from_app_metadata() FROM PUBLIC;

SELECT '052: app_metadata tenant fills an empty profile only, and never overwrites' AS message;
