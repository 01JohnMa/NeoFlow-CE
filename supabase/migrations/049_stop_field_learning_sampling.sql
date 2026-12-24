-- 2026-11-09 负责人决定不做自动写字段说明（ADR-0032）：停掉 ADR-0025 的五份样本采样，清空已存的文档片段。
-- 片段只在 field_learning_samples.snapshot 与 field_learning_batches.samples 里；scopes/families/log 不含原文，保留。
-- 表与函数保留，审核与历史候选读取不受影响；compensate_field_learning 只在 FIELD_LEARNING_MODEL_ENABLED=true 时被 worker 调用。
-- 以后要重开采样必须另起迁移重新挂触发器。scripts/verification/{integration,acceptance}.py 依赖采样，随本迁移退役。

DROP TRIGGER IF EXISTS collect_field_learning_after_commit ON public.processing_jobs;
DELETE FROM public.field_learning_batches;
DELETE FROM public.field_learning_samples;

SELECT pg_notify('pgrst', 'reload schema');
