-- 清掉 Extract 受理用例留下的行：test_extract_admission.sql 与 verify_extract_admission_race.sh。
-- 按租户 code 与幂等 owner 前缀定位，只动这两个用例的数据；两个用例运行前后都会跑本文件。

-- 首次运行时两张用例表还不存在，"does not exist, skipping" 不必每次都报
SET client_min_messages = warning;

DROP TABLE IF EXISTS _gate_extract_admission_docs;
DROP TABLE IF EXISTS _gate_extract_admission_results;

DELETE FROM idempotency_records
 WHERE owner LIKE 'extract-admission:%' OR owner LIKE 'extract-admission-race:%';

DELETE FROM results
 WHERE tenant_id IN (
     SELECT id FROM tenants
      WHERE code IN ('extract-admission', 'extract-admission-other', 'extract-admission-race')
 );
DELETE FROM processing_jobs
 WHERE tenant_id IN (
     SELECT id FROM tenants
      WHERE code IN ('extract-admission', 'extract-admission-other', 'extract-admission-race')
 );
DELETE FROM documents
 WHERE tenant_id IN (
     SELECT id FROM tenants
      WHERE code IN ('extract-admission', 'extract-admission-other', 'extract-admission-race')
 );
DELETE FROM tenants
 WHERE code IN ('extract-admission', 'extract-admission-other', 'extract-admission-race');
