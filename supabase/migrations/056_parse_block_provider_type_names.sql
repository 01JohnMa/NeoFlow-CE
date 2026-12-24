-- 056：清除带旧块类型名的已存解析数据。
--
-- 解析结果的块类型不再有内部词表，原样存放 MinerU 传来的类型名（doc_title / paragraph_title /
-- image / chart / equation ……）。旧内部名里 title / figure / formula 与 MinerU 的名字不同，
-- 带这三个名字的已存解析数据无法无损改回原名（title 分不出 doc_title 与 paragraph_title，
-- figure 分不出 image 与 chart），所以不再改写，直接清除；需要时重新解析即可得到原名。
--
-- 清除范围（只要块的 type 是 title / figure / formula 就算旧数据）：
--   results（sample_key = 'parse'）          整行删除
--   document_page_embeddings                  引用这些解析结果的页向量缓存，随之删除
--   quality_parse_artifacts                   含旧名的解析结果快照，整行删除
--   quality_extract_artifacts                 快照里的 parse 含旧名的行，整行删除
--                                             （没有解析快照的抽取快照在质量评估里没有用）
-- 不动的东西：processing_jobs 行本身、抽取结果（results.sample_key = 'extract'）、
-- field_learning_*、template_field_library 里的来源 job 记录。processing_jobs.parse_result_id
-- 指向被清除的解析结果时置为 NULL（该外键是 RESTRICT，不先解除就删不掉）；这些 job 之后
-- 取不到解析结果（get_parse_result 返回 404），重新提交解析即可。
--
-- 安全闸（命中即整个迁移失败并回滚，不会删到一半）：
--   1. 受影响的 job 里有未结束的（queued / pending / processing）：先等任务结束再迁移。
--   2. 受影响的 job 已被 field_quality_reports 或 field_quality_datasets 引用：这些质量评估
--      依赖原始快照，需要人工处理，迁移不替人决定。
--
-- 质量快照表有"不可改"触发器（045）；本迁移在同一事务内临时关闭它，删完立即恢复。
-- 迁移幂等：清除后再跑一次，不会再有任何行变化。

CREATE OR REPLACE FUNCTION pg_temp.has_retired_block_type(pages jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
  SELECT jsonb_path_exists(
    jsonb_build_object('pages', pages),
    '$.pages[*].blocks[*] ? (@.type == "title" || @.type == "figure" || @.type == "formula")')
$$;

DROP TABLE IF EXISTS pg_temp.retired_parse_results;
CREATE TEMP TABLE retired_parse_results AS
SELECT id, job_id FROM results
WHERE sample_key = 'parse' AND pg_temp.has_retired_block_type(data -> 'pages');

DROP TABLE IF EXISTS pg_temp.retired_parse_jobs;
CREATE TEMP TABLE retired_parse_jobs AS
SELECT job_id FROM retired_parse_results WHERE job_id IS NOT NULL
UNION
SELECT job_id FROM processing_jobs WHERE parse_result_id IN (SELECT id FROM retired_parse_results);

DROP TABLE IF EXISTS pg_temp.retired_quality_jobs;
CREATE TEMP TABLE retired_quality_jobs AS
SELECT job_id FROM quality_parse_artifacts WHERE pg_temp.has_retired_block_type(snapshot -> 'pages')
UNION
SELECT job_id FROM quality_extract_artifacts WHERE pg_temp.has_retired_block_type(snapshot -> 'parse' -> 'pages')
UNION
SELECT job_id FROM retired_parse_jobs;

DO $$
DECLARE in_flight bigint; quality_refs bigint;
BEGIN
  SELECT count(*) INTO in_flight
  FROM processing_jobs
  WHERE job_id IN (SELECT job_id FROM retired_parse_jobs)
    AND status NOT IN ('completed', 'failed');
  IF in_flight <> 0 THEN
    RAISE EXCEPTION '056: % 个任务仍在进行，请等任务结束后再迁移', in_flight;
  END IF;

  SELECT
    (SELECT count(*) FROM field_quality_reports
      WHERE job_id IN (SELECT job_id FROM retired_quality_jobs)
         OR candidate_job_id IN (SELECT job_id FROM retired_quality_jobs))
  + (SELECT count(*) FROM field_quality_datasets d
      WHERE EXISTS (SELECT 1 FROM retired_quality_jobs q WHERE position(q.job_id::text IN d.cases::text) > 0))
  INTO quality_refs;
  IF quality_refs <> 0 THEN
    RAISE EXCEPTION '056: % 条质量报告或数据集引用了将被清除的快照，需人工处理', quality_refs;
  END IF;
END $$;

-- 先解除 RESTRICT 外键，再删：job 行保留，只是不再指向已清除的解析结果。
UPDATE processing_jobs SET parse_result_id = NULL
WHERE parse_result_id IN (SELECT id FROM retired_parse_results);

DELETE FROM document_page_embeddings
WHERE parse_result_id IN (SELECT id FROM retired_parse_results);

DELETE FROM results WHERE id IN (SELECT id FROM retired_parse_results);

ALTER TABLE quality_parse_artifacts DISABLE TRIGGER immutable_quality;
ALTER TABLE quality_extract_artifacts DISABLE TRIGGER immutable_quality;

DELETE FROM quality_parse_artifacts WHERE job_id IN (SELECT job_id FROM retired_quality_jobs);
DELETE FROM quality_extract_artifacts WHERE job_id IN (SELECT job_id FROM retired_quality_jobs);

ALTER TABLE quality_parse_artifacts ENABLE TRIGGER immutable_quality;
ALTER TABLE quality_extract_artifacts ENABLE TRIGGER immutable_quality;

-- 自检：不应再有任何旧名残留。
DO $$
DECLARE leftover bigint;
BEGIN
  SELECT
    (SELECT count(*) FROM results
      WHERE sample_key = 'parse' AND pg_temp.has_retired_block_type(data -> 'pages'))
  + (SELECT count(*) FROM quality_parse_artifacts
      WHERE pg_temp.has_retired_block_type(snapshot -> 'pages'))
  + (SELECT count(*) FROM quality_extract_artifacts
      WHERE pg_temp.has_retired_block_type(snapshot -> 'parse' -> 'pages'))
  INTO leftover;
  IF leftover <> 0 THEN
    RAISE EXCEPTION '056: % rows still carry the retired block type names', leftover;
  END IF;
END $$;

DROP TABLE retired_quality_jobs;
DROP TABLE retired_parse_jobs;
DROP TABLE retired_parse_results;
