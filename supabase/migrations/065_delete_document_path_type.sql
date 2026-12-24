-- 065: 修复删除文档一直失败
--
-- delete_document_guarded（迁移 024）声明返回 TEXT，documents.file_path 是 VARCHAR(1000)
-- （迁移 000）。RETURN QUERY 要求类型完全一致，真实库上每次删除都报
-- “structure of query does not match function result type”并回滚，接口返回 500。
-- 函数体取自 024，只给 file_path 加了类型转换；签名和权限不变。

CREATE OR REPLACE FUNCTION delete_document_guarded(
    p_document_id UUID,
    p_requester_id UUID,
    p_is_admin BOOLEAN
)
RETURNS TABLE (
    out_status TEXT,
    out_file_path TEXT,
    out_reason TEXT
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_doc documents%ROWTYPE;
BEGIN
    SELECT * INTO v_doc FROM documents WHERE id = p_document_id;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'not_found', NULL::TEXT, 'document_unknown';
        RETURN;
    END IF;

    -- 与受理相同的租户锁：避免"检查时无任务、删除前又入队"
    PERFORM 1 FROM tenants WHERE id = v_doc.tenant_id FOR NO KEY UPDATE;

    SELECT * INTO v_doc FROM documents WHERE id = p_document_id;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'not_found', NULL::TEXT, 'document_unknown';
        RETURN;
    END IF;

    IF NOT (p_is_admin OR v_doc.user_id = p_requester_id) THEN
        RETURN QUERY SELECT 'not_found', NULL::TEXT, 'document_unavailable';
        RETURN;
    END IF;

    IF EXISTS (
        SELECT 1 FROM processing_jobs j
        WHERE j.tenant_id = v_doc.tenant_id
          AND j.status IN ('queued', 'processing')
          AND j.document_ids @> ARRAY[p_document_id]
    ) THEN
        RETURN QUERY SELECT 'conflict', NULL::TEXT, 'document_in_active_job';
        RETURN;
    END IF;

    DELETE FROM documents WHERE id = p_document_id;

    -- 文件清理由调用方在事务提交后执行；失败进入重试清理路径
    RETURN QUERY SELECT 'ok', v_doc.file_path::TEXT, NULL::TEXT;
END;
$$;

SELECT pg_notify('pgrst', 'reload schema');
