-- 注册触发器不再信任客户端可写的 raw_user_meta_data.tenant_id。
-- 只有 GoTrue Admin API 能写 raw_app_meta_data；管理员创建用户把租户放在那里，
-- 或在创建后用 service role 更新 profiles.tenant_id（scripts/create_user.py 两条都做）。
-- processing_logs 的管理员策略不再读取 JWT app_metadata.is_admin，改走 profiles.role。
SET statement_timeout = 0;
SET lock_timeout = 0;
SET row_security = on;

CREATE OR REPLACE FUNCTION auth._jwt_claims()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
    raw text;
BEGIN
    raw := NULLIF(current_setting('request.jwt.claims', true), '');
    IF raw IS NULL THEN
        RETURN NULL;
    END IF;
    BEGIN
        RETURN raw::jsonb;
    EXCEPTION WHEN others THEN
        RETURN NULL;
    END;
END;
$$;

CREATE OR REPLACE FUNCTION auth.role()
RETURNS text
LANGUAGE sql
STABLE
AS $$
  SELECT COALESCE(
    NULLIF(current_setting('request.jwt.claim.role', true), ''),
    auth._jwt_claims() ->> 'role'
  );
$$;

CREATE OR REPLACE FUNCTION auth.uid()
RETURNS uuid
LANGUAGE sql
STABLE
AS $$
  SELECT COALESCE(
    NULLIF(current_setting('request.jwt.claim.sub', true), ''),
    auth._jwt_claims() ->> 'sub'
  )::uuid;
$$;

ALTER FUNCTION auth._jwt_claims() OWNER TO supabase_auth_admin;
ALTER FUNCTION auth.role() OWNER TO supabase_auth_admin;
ALTER FUNCTION auth.uid() OWNER TO supabase_auth_admin;
GRANT EXECUTE ON FUNCTION auth._jwt_claims() TO anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION public.handle_new_user()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    v_tenant_id UUID;
BEGIN
    BEGIN
        v_tenant_id := NULLIF(NEW.raw_app_meta_data->>'tenant_id', '')::UUID;
    EXCEPTION WHEN invalid_text_representation THEN
        v_tenant_id := NULL;
    END;

    INSERT INTO public.profiles (id, tenant_id, role, display_name)
    VALUES (
        NEW.id,
        v_tenant_id,
        'user',
        COALESCE(NEW.raw_user_meta_data->>'display_name', NEW.email)
    );
    RETURN NEW;
END;
$$;

DROP POLICY IF EXISTS "管理员可以查看所有处理日志" ON processing_logs;
CREATE POLICY "管理员可以查看所有处理日志" ON processing_logs
    FOR SELECT USING (get_current_user_role() = 'super_admin');

SELECT '049: signup ignores client tenant_id; processing_logs admin uses profiles.role' AS message;
