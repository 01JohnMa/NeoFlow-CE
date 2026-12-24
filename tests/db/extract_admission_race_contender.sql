-- 竞争会话（后台运行，每个一份文档）。持锁会话是 extract_admission_race_holder.sql。
-- psql -v scenario=<R1|R2|R3|R5> -v idx=<序号> -f 本文件
--
-- 等到持锁信号（用例专用的 advisory lock 已被别的会话持有）之后才发起受理，于是 N 个会话
-- 同时卡在租户受理锁上；放锁后依次进入 admit_extract_request。返回值记进结果表。
-- 信号只看别的会话是否持有那把锁，自己不去拿：竞争会话之间不会互相误发信号。
--
--   R1 同一份内容、不带幂等键   → 先到的一次 ok，其余 conflict/document_in_active_job
--   R2 同一份内容、同键同指纹   → 一次 ok，其余 reused 并指向同一个 Job
--   R3 同一个幂等键、不同指纹   → 一次 ok，其余 conflict/idempotency_key_reused_with_different_request
--   R5 内容各不相同、不带幂等键 → 全部 ok（对照：受理锁不误拒互不相干的提交）

SET gate.scenario TO :'scenario';
SET gate.idx TO :'idx';

DO $$
DECLARE
    v_key bigint := hashtextextended('extract-admission-race', 0);
    v_spins int := 0;
BEGIN
    LOOP
        EXIT WHEN EXISTS (
            SELECT 1 FROM pg_locks
             WHERE locktype = 'advisory' AND granted
               AND classid = ((v_key >> 32) & 4294967295)::oid
               AND objid = (v_key & 4294967295)::oid
               AND pid <> pg_backend_pid()
        );
        PERFORM pg_sleep(0.01);
        v_spins := v_spins + 1;
        IF v_spins > 2000 THEN
            RAISE EXCEPTION '竞争会话 %/%：20 秒内没等到持锁信号', current_setting('gate.scenario'), current_setting('gate.idx');
        END IF;
    END LOOP;
END $$;

INSERT INTO _gate_extract_admission_results (scenario, idx, status, reason, job_id, document_id)
SELECT d.scenario, d.idx, a.out_status, a.out_reason, a.out_job_id, a.out_document_id
  FROM _gate_extract_admission_docs d
 CROSS JOIN LATERAL public.admit_extract_request(
    (SELECT t.id FROM tenants t WHERE t.code = 'extract-admission-race'),
    d.user_id, false, d.doc_id,
    '{"capability":"extract","spec_version":"1"}'::jsonb,
    NULL, NULL, NULL,
    TRUE,
    -- R3 用自己的键：R2 已经把 K 绑定给了它的指纹，换指纹的用例得从一个空闲的键开始
    CASE WHEN d.scenario IN ('R2', 'R3') THEN 'extract-admission-race:owner' END,
    CASE d.scenario WHEN 'R2' THEN 'K' WHEN 'R3' THEN 'K3' END,
    CASE d.scenario WHEN 'R2' THEN 'same-fingerprint' WHEN 'R3' THEN 'fp-' || d.idx END,
    false, NULL
 ) AS a
 WHERE d.scenario = current_setting('gate.scenario')
   AND d.idx = current_setting('gate.idx')::int;
