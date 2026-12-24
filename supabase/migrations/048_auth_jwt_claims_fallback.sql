-- PostgREST 11 把 JWT 放在 request.jwt.claims。
-- 旧的 request.jwt.claim.sub / role 在 PGRST_DB_USE_LEGACY_GUCS=true 时仍可能为空，
-- 于是 auth.uid() 为空，用户通道的 RLS 把本人行也滤掉，自助更新表现为 0 行成功。
-- 读 claims JSON 作为回退，旧 GUC 仍优先。
SET statement_timeout = 0;
SET lock_timeout = 0;

CREATE OR REPLACE FUNCTION auth.role()
RETURNS text
LANGUAGE sql
STABLE
AS $$
  SELECT COALESCE(
    NULLIF(current_setting('request.jwt.claim.role', true), ''),
    NULLIF(current_setting('request.jwt.claims', true), '')::jsonb ->> 'role'
  );
$$;

CREATE OR REPLACE FUNCTION auth.uid()
RETURNS uuid
LANGUAGE sql
STABLE
AS $$
  SELECT COALESCE(
    NULLIF(current_setting('request.jwt.claim.sub', true), ''),
    NULLIF(current_setting('request.jwt.claims', true), '')::jsonb ->> 'sub'
  )::uuid;
$$;

ALTER FUNCTION auth.role() OWNER TO supabase_auth_admin;
ALTER FUNCTION auth.uid() OWNER TO supabase_auth_admin;

SELECT '048: auth.uid/auth.role read request.jwt.claims when legacy GUCs are empty' AS message;
