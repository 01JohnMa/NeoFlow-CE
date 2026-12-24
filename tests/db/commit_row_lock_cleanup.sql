-- 清掉 commit_row_lock_fixture.sql 留下的行。按租户 code 定位，只动本用例的数据。
-- commit 用例完成过一次成功交卷，045 留下的抽取质量快照不可删除，会留在库里；
-- 所以 commit 用例只能对一次性数据库运行，需要保持干净的库只跑 expire 用例。

DELETE FROM field_learning_collection_log
 WHERE job_id IN (SELECT job_id FROM processing_jobs
                   WHERE tenant_id = (SELECT id FROM tenants WHERE code = 'commit-row-lock'));
DELETE FROM processing_jobs WHERE tenant_id = (SELECT id FROM tenants WHERE code = 'commit-row-lock');
DELETE FROM results WHERE tenant_id = (SELECT id FROM tenants WHERE code = 'commit-row-lock');
DELETE FROM documents WHERE tenant_id = (SELECT id FROM tenants WHERE code = 'commit-row-lock');
DELETE FROM tenants WHERE code = 'commit-row-lock';
