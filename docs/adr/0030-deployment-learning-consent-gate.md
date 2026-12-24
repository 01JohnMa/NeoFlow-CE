# ADR-0030: Deployment gate and visible free extraction

**Status: accepted for this deployment** (2026-11-06; deployment-level gate, not per-document consent).

**2026-11-10 修订：** 字段学习与质量评估的应用代码已移除（`services/field_learning.py`、`services/field_quality.py`、`/api/extract/field-candidates/*` 与 `/api/extract/quality-reports/*` 路由、worker 补偿、`FIELD_LEARNING_MODEL_ENABLED`）。迁移 040–049 及其表和函数保留不动；库里遗留的这两类任务被认领后按未注册能力判失败。

Background field learning model access defaults off via FIELD_LEARNING_MODEL_ENABLED=false. Both compensation paths are skipped and the handler rejects before claim renewal or provider access. Trigger-created jobs are fenced to an explicit failure through the existing worker exception path; this is not a learned candidate and may require an authorized retry after data policy approval. This global setting is not per-document consent; it must remain false in this deployment. Fake adapters opt in only in isolated tests. No existing data transmission authorization is inferred from deployment.

Migration046 revokes backend direct access to reviewer grants and approved catalogs. Existing SECURITY DEFINER RPCs remain the permitted read/review boundary; it creates no reviewer or catalog authority.040–046 apply only when absent with transactional ledger records and bounded locking. Existing migrations are not replayed from an incomplete historical ledger.

The authenticated /extract page adds a document file plus newline-separated field names entrypoint calling the existing direct API. It requires no template/describe and retains the existing template path. Runtime extraction still needs configured parser/model services; UI visibility is not real OCR/LLM accuracy proof.
