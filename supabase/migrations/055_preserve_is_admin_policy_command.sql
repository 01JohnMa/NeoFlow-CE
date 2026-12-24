-- 051 把含 is_admin 的策略一律改成 FOR ALL，SELECT 策略升级后会多出写权限。
-- 本迁移收窄：只处理已知策略名，并按原来的 polcmd 重建。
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
    command_sql text;
    replaced integer := 0;
BEGIN
    FOR rec IN
        SELECT n.nspname AS schema_name,
               c.relname AS table_name,
               pol.polname AS policy_name,
               pol.polcmd AS command_code
        FROM pg_policy pol
        JOIN pg_class c ON c.oid = pol.polrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relkind = 'r'
          AND pol.polname IN (
              '管理员可以查看所有文档',
              '管理员可以查看所有检验报告',
              '管理员可以查看所有快递单',
              '管理员可以查看所有抽样单',
              '管理员可以查看所有处理日志',
              '管理员可以查看所有照明报告'
          )
          AND (
            COALESCE(pg_get_expr(pol.polqual, pol.polrelid), '') ILIKE '%is_admin%'
            OR COALESCE(pg_get_expr(pol.polwithcheck, pol.polrelid), '') ILIKE '%is_admin%'
          )
    LOOP
        command_sql := CASE rec.command_code
            WHEN 'r' THEN 'SELECT'
            WHEN 'a' THEN 'INSERT'
            WHEN 'w' THEN 'UPDATE'
            WHEN 'd' THEN 'DELETE'
            ELSE 'ALL'
        END;
        EXECUTE format(
            'DROP POLICY %I ON %I.%I',
            rec.policy_name, rec.schema_name, rec.table_name
        );
        EXECUTE format(
            'CREATE POLICY %I ON %I.%I FOR %s USING (get_current_user_role() = ''super_admin'')',
            rec.policy_name, rec.schema_name, rec.table_name, command_sql
        );
        replaced := replaced + 1;
    END LOOP;
    RETURN replaced;
END;
$$;

REVOKE ALL ON FUNCTION public.replace_jwt_is_admin_policies() FROM PUBLIC;

SELECT public.replace_jwt_is_admin_policies();
SELECT '055: known is_admin policies keep their original command' AS message;
