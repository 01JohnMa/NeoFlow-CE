-- GoTrue Admin API 创建用户时，raw_app_meta_data 往往在 INSERT 之后的 UPDATE 才写全。
-- 049 的 INSERT 触发器因此看不到管理员放入 app_metadata 的 tenant_id。
-- 本迁移在 app_metadata 更新时同步 profiles.tenant_id。
-- 仍然不读 raw_user_meta_data.tenant_id：公开注册写不了 app_metadata。
-- app_metadata 没有合法 tenant_id 时不改 profiles，避免登录刷新把租户清空。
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
BEGIN
    IF NEW.raw_app_meta_data IS NOT DISTINCT FROM OLD.raw_app_meta_data THEN
        RETURN NEW;
    END IF;
    BEGIN
        v_tenant_id := NULLIF(NEW.raw_app_meta_data->>'tenant_id', '')::UUID;
    EXCEPTION WHEN invalid_text_representation THEN
        RETURN NEW;
    END;
    IF v_tenant_id IS NULL THEN
        RETURN NEW;
    END IF;
    UPDATE public.profiles
    SET tenant_id = v_tenant_id
    WHERE id = NEW.id
      AND tenant_id IS DISTINCT FROM v_tenant_id;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS on_auth_user_app_metadata ON auth.users;
CREATE TRIGGER on_auth_user_app_metadata
    AFTER UPDATE OF raw_app_meta_data ON auth.users
    FOR EACH ROW
    EXECUTE FUNCTION public.sync_profile_tenant_from_app_metadata();

SELECT '050: profile tenant follows app_metadata updates, not client user_metadata' AS message;
