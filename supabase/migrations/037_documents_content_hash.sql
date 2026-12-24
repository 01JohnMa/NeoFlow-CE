-- 037: documents.content_hash —— 直连 Extract 在途去重（ADR-0013）
--
-- 对端契约行为要求：同一文件重复提交返回 409。Document Ingestion 对最终存储
-- 字节（单文件原样；多文件为拼装产物）计算 SHA-256 并落库；受理 data_schema
-- 直连请求时，若同租户已存在内容相同且未终态（queued/processing）的抽取任务
-- 则拒绝。历史行为 NULL，不回填；多文件拼装提交豁免去重。

ALTER TABLE documents
    ADD COLUMN IF NOT EXISTS content_hash TEXT;

CREATE INDEX IF NOT EXISTS idx_documents_tenant_content_hash
    ON documents (tenant_id, content_hash)
    WHERE content_hash IS NOT NULL;
