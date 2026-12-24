-- 051-053 与 050 收紧后的回归。在已迁移的库上执行，整段事务回滚。
BEGIN;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_policy pol
        JOIN pg_class c ON c.oid = pol.polrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND (
            COALESCE(pg_get_expr(pol.polqual, pol.polrelid), '') ILIKE '%is_admin%'
            OR COALESCE(pg_get_expr(pol.polwithcheck, pol.polrelid), '') ILIKE '%is_admin%'
          )
    ) THEN
        RAISE EXCEPTION 'a public policy still trusts is_admin';
    END IF;
END $$;

CREATE TABLE public._rls_is_admin_probe (id int);
ALTER TABLE public._rls_is_admin_probe ENABLE ROW LEVEL SECURITY;
CREATE POLICY "管理员可以查看所有照明报告" ON public._rls_is_admin_probe
    FOR SELECT USING ((auth.jwt() -> 'app_metadata' ->> 'is_admin')::boolean = true);
CREATE POLICY bad_is_admin ON public._rls_is_admin_probe
    FOR SELECT USING ((auth.jwt() -> 'app_metadata' ->> 'is_admin')::boolean = true);
SELECT public.replace_jwt_is_admin_policies();
DO $$
DECLARE
    known_cmd "char";
    known_expr text;
    unknown_expr text;
BEGIN
    SELECT pol.polcmd, pg_get_expr(pol.polqual, pol.polrelid)
      INTO known_cmd, known_expr
    FROM pg_policy pol
    JOIN pg_class c ON c.oid = pol.polrelid
    WHERE c.relname = '_rls_is_admin_probe'
      AND pol.polname = '管理员可以查看所有照明报告';
    IF known_cmd IS DISTINCT FROM 'r' THEN
        RAISE EXCEPTION 'known policy command changed from SELECT to %', known_cmd;
    END IF;
    IF known_expr ILIKE '%is_admin%' OR known_expr NOT LIKE '%get_current_user_role()%' THEN
        RAISE EXCEPTION 'known policy expression was not rewritten: %', known_expr;
    END IF;
    SELECT pg_get_expr(pol.polqual, pol.polrelid)
      INTO unknown_expr
    FROM pg_policy pol
    JOIN pg_class c ON c.oid = pol.polrelid
    WHERE c.relname = '_rls_is_admin_probe'
      AND pol.polname = 'bad_is_admin';
    IF unknown_expr NOT ILIKE '%is_admin%' THEN
        RAISE EXCEPTION 'unknown policy was rewritten';
    END IF;
END $$;

-- 伪造 user_metadata.tenant_id 不得绑定；app_metadata 从空变为真实租户且 profile 为空时才填充。
INSERT INTO auth.users (id, email, raw_user_meta_data, raw_app_meta_data)
VALUES (
    '05100000-0000-4000-8000-000000000001',
    'forged-tenant@example.invalid',
    jsonb_build_object('tenant_id', (SELECT id::text FROM tenants WHERE code = 'default'), 'display_name', 'forged'),
    '{}'::jsonb
);
DO $$
BEGIN
    IF (SELECT tenant_id FROM profiles WHERE id = '05100000-0000-4000-8000-000000000001') IS NOT NULL THEN
        RAISE EXCEPTION 'client user_metadata.tenant_id was applied';
    END IF;
END $$;

UPDATE auth.users
SET raw_app_meta_data = jsonb_build_object('tenant_id', (SELECT id::text FROM tenants WHERE code = 'default'))
WHERE id = '05100000-0000-4000-8000-000000000001';
DO $$
BEGIN
    IF (SELECT tenant_id FROM profiles WHERE id = '05100000-0000-4000-8000-000000000001')
        IS DISTINCT FROM (SELECT id FROM tenants WHERE code = 'default') THEN
        RAISE EXCEPTION 'empty profile was not filled when app_metadata.tenant_id first appeared';
    END IF;
END $$;

-- 刷新 app_metadata 但 tenant_id 不变，不得覆盖后来改过的 profile 租户。
INSERT INTO tenants (id, name, code)
VALUES ('05100000-0000-4000-8000-0000000000aa', 'probe-other', 'probe-other');
UPDATE profiles
SET tenant_id = '05100000-0000-4000-8000-0000000000aa'
WHERE id = '05100000-0000-4000-8000-000000000001';
UPDATE auth.users
SET raw_app_meta_data = raw_app_meta_data || '{"provider":"email"}'::jsonb
WHERE id = '05100000-0000-4000-8000-000000000001';
DO $$
BEGIN
    IF (SELECT tenant_id FROM profiles WHERE id = '05100000-0000-4000-8000-000000000001')
        IS DISTINCT FROM '05100000-0000-4000-8000-0000000000aa'::uuid THEN
        RAISE EXCEPTION 'stale app_metadata.tenant_id overwrote the current profile tenant';
    END IF;
END $$;

-- app_metadata.tenant_id 改成另一个值时，也不覆盖已有 profile 租户。
UPDATE auth.users
SET raw_app_meta_data = jsonb_build_object('tenant_id', (SELECT id::text FROM tenants WHERE code = 'default'))
WHERE id = '05100000-0000-4000-8000-000000000001';
DO $$
BEGIN
    IF (SELECT tenant_id FROM profiles WHERE id = '05100000-0000-4000-8000-000000000001')
        IS DISTINCT FROM '05100000-0000-4000-8000-0000000000aa'::uuid THEN
        RAISE EXCEPTION 'changed app_metadata.tenant_id overwrote a non-empty profile';
    END IF;
END $$;

-- 升级：本人不能把 role 改成 super_admin。降级：service_role 可以把管理员改回 user。
INSERT INTO auth.users (id, email, raw_user_meta_data, raw_app_meta_data)
VALUES (
    '05100000-0000-4000-8000-000000000002',
    'role-probe@example.invalid',
    '{"display_name":"role"}'::jsonb,
    '{}'::jsonb
);
UPDATE profiles SET role = 'tenant_admin', tenant_id = (SELECT id FROM tenants WHERE code = 'default')
WHERE id = '05100000-0000-4000-8000-000000000002';

SELECT set_config('request.jwt.claim.sub', '05100000-0000-4000-8000-000000000002', true);
SELECT set_config('request.jwt.claim.role', 'authenticated', true);
SELECT set_config('request.jwt.claims', '{"sub":"05100000-0000-4000-8000-000000000002","role":"authenticated"}', true);
SET ROLE authenticated;
DO $$
BEGIN
    UPDATE profiles
    SET role = 'super_admin'
    WHERE id = '05100000-0000-4000-8000-000000000002';
    RAISE EXCEPTION 'self role upgrade was not rejected';
EXCEPTION WHEN insufficient_privilege THEN
    NULL;
END $$;
RESET ROLE;
DO $$
BEGIN
    IF (SELECT role FROM profiles WHERE id = '05100000-0000-4000-8000-000000000002') <> 'tenant_admin' THEN
        RAISE EXCEPTION 'self role upgrade changed the stored role';
    END IF;
END $$;

SELECT set_config('request.jwt.claim.role', 'service_role', true);
SELECT set_config('request.jwt.claims', '{"role":"service_role"}', true);
SET ROLE service_role;
UPDATE profiles
SET role = 'user', tenant_id = NULL
WHERE id = '05100000-0000-4000-8000-000000000002';
RESET ROLE;
DO $$
BEGIN
    IF (SELECT role FROM profiles WHERE id = '05100000-0000-4000-8000-000000000002') <> 'user'
       OR (SELECT tenant_id FROM profiles WHERE id = '05100000-0000-4000-8000-000000000002') IS NOT NULL THEN
        RAISE EXCEPTION 'service_role demotion did not clear role and tenant';
    END IF;
END $$;

-- 降级前 app_metadata 里已经有租户。降级把 profile 清空后，只刷新其它键、不改 tenant_id，不得写回。
UPDATE auth.users
SET raw_app_meta_data = jsonb_build_object(
    'tenant_id', (SELECT id::text FROM tenants WHERE code = 'default'),
    'provider', 'email'
)
WHERE id = '05100000-0000-4000-8000-000000000002';
UPDATE profiles
SET role = 'user', tenant_id = NULL
WHERE id = '05100000-0000-4000-8000-000000000002';
UPDATE auth.users
SET raw_app_meta_data = raw_app_meta_data || '{"touch":"refresh"}'::jsonb
WHERE id = '05100000-0000-4000-8000-000000000002';
DO $$
BEGIN
    IF (SELECT tenant_id FROM profiles WHERE id = '05100000-0000-4000-8000-000000000002') IS NOT NULL THEN
        RAISE EXCEPTION 'demoted profile was rebound by a stale app_metadata refresh';
    END IF;
END $$;

SELECT public.audit_profile_tenant_bindings();
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM tenant_binding_audit
        WHERE user_id = '05100000-0000-4000-8000-000000000001'
          AND action = 'mismatch_left_unchanged'
    ) THEN
        RAISE EXCEPTION 'mismatch was not recorded';
    END IF;
    IF EXISTS (
        SELECT 1 FROM profiles
        WHERE id = '05100000-0000-4000-8000-000000000001'
          AND tenant_id IS DISTINCT FROM '05100000-0000-4000-8000-0000000000aa'::uuid
    ) THEN
        RAISE EXCEPTION 'audit repair overwrote a non-empty mismatched profile';
    END IF;
END $$;

SELECT public.quarantine_untrusted_tenant_bindings();
DO $$
BEGIN
    IF (SELECT access_quarantined FROM profiles WHERE id = '05100000-0000-4000-8000-000000000001') IS NOT TRUE
       OR (SELECT tenant_id FROM profiles WHERE id = '05100000-0000-4000-8000-000000000001') IS NOT NULL
       OR (SELECT role FROM profiles WHERE id = '05100000-0000-4000-8000-000000000001') <> 'user' THEN
        RAISE EXCEPTION 'conflicting tenant binding was not quarantined';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM tenant_binding_audit
        WHERE user_id = '05100000-0000-4000-8000-000000000001'
          AND action = 'quarantined'
    ) THEN
        RAISE EXCEPTION 'quarantine was not audited';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_policy
        WHERE polname = 'super admin reads tenant binding audit'
    ) THEN
        RAISE EXCEPTION 'super_admin audit policy remains without a table grant';
    END IF;
END $$;

ROLLBACK;
