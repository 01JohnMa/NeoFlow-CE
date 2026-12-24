-- 000_init 的检验报告、快递单、抽样单、照明报告管理员策略信任 JWT app_metadata.is_admin。
-- 023 会删掉这些表。本迁移不改历史文件：表还在时拆掉 is_admin 策略，
-- 改成与 049 相同的 profiles.role 判断；表已经不在时什么都不做。
-- 同时扫 public 里其余仍含 is_admin 的策略，避免漏网。
SET statement_timeout = 0;
SET lock_timeout = 0;
SET row_security = on;

CREATE OR REPLACE FUNCTION public.replace_jwt_is_admin_policies()
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    rec record;
    policy_name text;
    replaced integer := 0;
BEGIN
    FOR rec IN
        SELECT n.nspname AS schema_name, c.relname AS table_name, pol.polname AS policy_name
        FROM pg_policy pol
        JOIN pg_class c ON c.oid = pol.polrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relkind = 'r'
          AND (
            COALESCE(pg_get_expr(pol.polqual, pol.polrelid), '') ILIKE '%is_admin%'
            OR COALESCE(pg_get_expr(pol.polwithcheck, pol.polrelid), '') ILIKE '%is_admin%'
          )
    LOOP
        EXECUTE format(
            'DROP POLICY %I ON %I.%I',
            rec.policy_name, rec.schema_name, rec.table_name
        );
        policy_name := left('profile_role_admin_' || rec.table_name, 63);
        IF NOT EXISTS (
            SELECT 1
            FROM pg_policy pol
            JOIN pg_class c ON c.oid = pol.polrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = rec.schema_name
              AND c.relname = rec.table_name
              AND pol.polname = policy_name
        ) THEN
            EXECUTE format(
                'CREATE POLICY %I ON %I.%I FOR ALL USING (get_current_user_role() = ''super_admin'')',
                policy_name, rec.schema_name, rec.table_name
            );
        END IF;
        replaced := replaced + 1;
    END LOOP;
    RETURN replaced;
END;
$$;

REVOKE ALL ON FUNCTION public.replace_jwt_is_admin_policies() FROM PUBLIC;

SELECT public.replace_jwt_is_admin_policies();
SELECT '051: public RLS policies no longer trust JWT app_metadata.is_admin' AS message;
