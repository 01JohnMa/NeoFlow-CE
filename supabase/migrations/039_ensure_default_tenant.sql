-- ============================================================
-- MIGRATION 039: 保证存在默认租户与默认项目（中性命名，幂等）
-- ============================================================
-- 社区形态不带 032/032b/035（含公司租户命名），空库上没有任何租户，
-- 首个用户无处可归。本迁移在三种库形态下都安全：
--   * 已有该租户 ID（内部库，032 已命名）→ 租户与项目均不改动；
--   * 空库（社区形态）→ 创建中性默认租户及其默认项目；
--   * ai_center_tenant_id 列由 035 引入，此处 IF NOT EXISTS 兜底，
--     供休眠的网关映射代码（api/dependencies/auth.py）在社区库上查询不报错。
SET statement_timeout = 0;
SET lock_timeout = 0;
SET row_security = on;
SET request.jwt.claim.role = 'service_role';

ALTER TABLE public.tenants
    ADD COLUMN IF NOT EXISTS ai_center_tenant_id TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_tenants_ai_center_tenant_id
    ON public.tenants(ai_center_tenant_id)
    WHERE ai_center_tenant_id IS NOT NULL;

INSERT INTO public.tenants (id, name, code, description, is_active)
SELECT
    'a0000000-0000-0000-0000-000000000001',
    'default',
    'default',
    '默认租户',
    TRUE
WHERE NOT EXISTS (
    SELECT 1 FROM public.tenants
    WHERE id = 'a0000000-0000-0000-0000-000000000001'
);

INSERT INTO public.projects (tenant_id, name, description, is_default)
SELECT t.id, '默认项目', '租户默认项目（Configuration 的默认归属）', TRUE
FROM public.tenants AS t
WHERE t.id = 'a0000000-0000-0000-0000-000000000001'
  AND NOT EXISTS (
      SELECT 1 FROM public.projects AS p WHERE p.tenant_id = t.id AND p.is_default
  );

SELECT pg_notify('pgrst', 'reload schema');
SELECT '039: default tenant and default project ensured' AS message;
