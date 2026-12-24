-- 049 之后 auth.uid/auth.role 的回归。在已迁移的库上执行，包在事务里并回滚。
BEGIN;

SELECT set_config('request.jwt.claim.sub', '', true);
SELECT set_config('request.jwt.claim.role', '', true);
SELECT set_config(
    'request.jwt.claims',
    '{"sub":"11111111-1111-1111-1111-111111111111","role":"authenticated","user_metadata":{"role":"super_admin"}}',
    true
);
DO $$
BEGIN
    IF auth.uid()::text IS DISTINCT FROM '11111111-1111-1111-1111-111111111111' THEN
        RAISE EXCEPTION 'json-only sub was not read';
    END IF;
    IF auth.role() IS DISTINCT FROM 'authenticated' THEN
        RAISE EXCEPTION 'user_metadata.role must not become auth.role(), got %', auth.role();
    END IF;
END $$;

SELECT set_config('request.jwt.claim.sub', '22222222-2222-2222-2222-222222222222', true);
SELECT set_config('request.jwt.claim.role', 'service_role', true);
SELECT set_config(
    'request.jwt.claims',
    '{"sub":"11111111-1111-1111-1111-111111111111","role":"authenticated"}',
    true
);
DO $$
BEGIN
    IF auth.uid()::text IS DISTINCT FROM '22222222-2222-2222-2222-222222222222' THEN
        RAISE EXCEPTION 'legacy sub GUC must win over JSON';
    END IF;
    IF auth.role() IS DISTINCT FROM 'service_role' THEN
        RAISE EXCEPTION 'legacy role GUC must win over JSON, got %', auth.role();
    END IF;
END $$;

SELECT set_config('request.jwt.claim.sub', '', true);
SELECT set_config('request.jwt.claim.role', '', true);
SELECT set_config('request.jwt.claims', '{', true);
DO $$
BEGIN
    IF auth.uid() IS NOT NULL OR auth.role() IS NOT NULL THEN
        RAISE EXCEPTION 'invalid JSON must fail closed, uid=% role=%', auth.uid(), auth.role();
    END IF;
END $$;

ROLLBACK;
