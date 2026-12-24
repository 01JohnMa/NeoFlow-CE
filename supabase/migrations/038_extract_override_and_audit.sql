-- 038: 按次覆盖挂在 Configuration 上（ADR-0015）
--
-- 1) configurations.accepts_caller_field_set：发布级开关（顶层列，不进 definition、
--    不进 Revision）。开启后平台直连 /extract 才接受该配置的 data_schema 覆盖。
--    存顶层列的原因：改 definition 会把已发布配置打回 draft（404 窗口），拨开关
--    必须是零中断操作；代价是不进 Revision 审计，由 ADR-0015 记录该取舍。
-- 2) processing_jobs.configuration_id：覆盖分支 Job（configuration_revision_id 为
--    NULL、只冻结 execution_spec）的审计锚点——配置删除守卫（审计链检查）据此
--    统计覆盖分支 Job。模版分支 Job 同样落该值便于直查；历史行为 NULL，不回填。
--    严禁给覆盖分支 Job 写 configuration_revision_id（会触发结果视图
--    definition_mismatch 守卫）。

ALTER TABLE configurations
    ADD COLUMN IF NOT EXISTS accepts_caller_field_set BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE processing_jobs
    ADD COLUMN IF NOT EXISTS configuration_id UUID;

CREATE INDEX IF NOT EXISTS idx_processing_jobs_configuration_id
    ON processing_jobs (configuration_id)
    WHERE configuration_id IS NOT NULL;
