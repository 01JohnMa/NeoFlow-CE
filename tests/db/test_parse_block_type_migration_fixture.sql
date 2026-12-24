-- 056 的测试数据：必须在已开启的事务里执行（调用方负责 BEGIN / ROLLBACK）。
-- 建立 _fx(name, id) 记录各行的 id，供断言按名字取用。
--
--   jA  已完成，解析含旧名（title/figure/formula），抽取结果 + 页向量缓存 + 两种质量快照；绑定了该解析
--   jB  已完成，解析已是 MinerU 原名（doc_title/chart/equation/page_number）；同样带抽取结果、缓存、快照
--   jC  已完成的纯解析任务，解析含旧名，没有绑定
--   jD  失败的任务，解析含旧名（形状异常：混有非对象块），绑定了该解析
--   jZ  已完成，解析不含旧名但抽取结果里恰好有旧名字面量；质量抽取快照里没有解析（采集失败时为 null）
--   另有：pages 不是数组的 parse 行、无任务的孤立质量快照（旧名一份、原名一份）。
CREATE TEMP TABLE _fx (name text PRIMARY KEY, id uuid NOT NULL);

DO $$
DECLARE
    v_tenant uuid;
    v_doc uuid;
    v_old jsonb;
    v_new jsonb;
    v_stray jsonb;
    j_a uuid := gen_random_uuid();
    j_b uuid := gen_random_uuid();
    j_c uuid := gen_random_uuid();
    j_d uuid := gen_random_uuid();
    j_z uuid := gen_random_uuid();
    r_id uuid;
BEGIN
    INSERT INTO tenants (name, code) VALUES ('block-type-migration', 'block-type-migration') RETURNING id INTO v_tenant;
    INSERT INTO documents (file_name, file_path, tenant_id) VALUES ('f.pdf', 'blocktype/f.pdf', v_tenant) RETURNING id INTO v_doc;
    INSERT INTO _fx VALUES ('tenant', v_tenant), ('doc', v_doc), ('jA', j_a), ('jB', j_b), ('jC', j_c), ('jD', j_d), ('jZ', j_z);

    v_old := jsonb_build_object(
        'markdown', 'md',
        'engine', jsonb_build_object('provider_block_types', jsonb_build_object('title', 9)),
        'pages', jsonb_build_array(
            jsonb_build_object('page_no', 1, 'width', 100, 'height', 200, 'blocks', jsonb_build_array(
                jsonb_build_object('id', 'p1-b1', 'type', 'title', 'text', '总则', 'reading_order', 1),
                jsonb_build_object('id', 'p1-b2', 'type', 'text', 'text', '正文', 'reading_order', 2),
                jsonb_build_object('id', 'p1-b3', 'type', 'figure', 'image_path', 'images/a.png', 'reading_order', 3),
                jsonb_build_object('id', 'p1-b4', 'type', 'formula', 'latex', 'x^{2}', 'reading_order', 4))),
            jsonb_build_object('page_no', 2, 'width', 100, 'height', 200, 'blocks', '[]'::jsonb)));
    -- 已是 MinerU 原名（新代码写入的）：不含 title/figure/formula，一个字都不能动。
    v_new := jsonb_build_object('pages', jsonb_build_array(
        jsonb_build_object('page_no', 1, 'blocks', jsonb_build_array(
            jsonb_build_object('id', 'p1-b1', 'type', 'doc_title', 'text', '标题'),
            jsonb_build_object('id', 'p1-b2', 'type', 'chart', 'image_path', 'images/c.png'),
            jsonb_build_object('id', 'p1-b3', 'type', 'equation', 'latex', 'y'),
            jsonb_build_object('id', 'p1-b4', 'type', 'paragraph_title', 'text', '小节'),
            jsonb_build_object('id', 'p1-b5', 'type', 'image', 'image_path', 'images/d.png'),
            jsonb_build_object('id', 'p1-b6', 'type', 'page_number', 'text', '3')))));
    -- 形状异常：没有 blocks 的页、混有非对象的块；其中的对象块带旧名。
    v_stray := jsonb_build_object('pages', jsonb_build_array(
        jsonb_build_object('page_no', 1),
        jsonb_build_object('page_no', 2, 'blocks', jsonb_build_array('title', 7, jsonb_build_object('type', 'title')))));

    INSERT INTO processing_jobs (job_id, status, tenant_id) VALUES
        (j_a, 'completed', v_tenant), (j_b, 'completed', v_tenant), (j_c, 'completed', v_tenant),
        (j_d, 'failed', v_tenant), (j_z, 'completed', v_tenant);

    -- jA：旧名解析 + 抽取结果 + 绑定 + 页向量缓存
    INSERT INTO results (tenant_id, job_id, sample_key, data, updated_at) VALUES (v_tenant, j_a, 'parse', v_old, '2020-01-01 00:00:00+00') RETURNING id INTO r_id;
    INSERT INTO _fx VALUES ('parse_a', r_id);
    UPDATE processing_jobs SET parse_result_id = r_id WHERE job_id = j_a;
    INSERT INTO document_page_embeddings (tenant_id, document_id, parse_result_id, source_document_hash, physical_page_no, page_state, text_profile_hash, embedding_profile_hash)
    VALUES (v_tenant, v_doc, r_id, 'h', 1, 'blank', 't', 'e');
    INSERT INTO results (tenant_id, job_id, sample_key, data, updated_at) VALUES (v_tenant, j_a, 'extract', '{"field": "值A"}', '2020-01-01 00:00:00+00') RETURNING id INTO r_id;
    INSERT INTO _fx VALUES ('extract_a', r_id);

    -- jB：原名解析 + 抽取结果 + 绑定 + 页向量缓存
    INSERT INTO results (tenant_id, job_id, sample_key, data, updated_at) VALUES (v_tenant, j_b, 'parse', v_new, '2020-01-01 00:00:00+00') RETURNING id INTO r_id;
    INSERT INTO _fx VALUES ('parse_b', r_id);
    UPDATE processing_jobs SET parse_result_id = r_id WHERE job_id = j_b;
    INSERT INTO document_page_embeddings (tenant_id, document_id, parse_result_id, source_document_hash, physical_page_no, page_state, text_profile_hash, embedding_profile_hash)
    VALUES (v_tenant, v_doc, r_id, 'h', 1, 'blank', 't', 'e');
    INSERT INTO results (tenant_id, job_id, sample_key, data, updated_at) VALUES (v_tenant, j_b, 'extract', '{"field": "值B"}', '2020-01-01 00:00:00+00') RETURNING id INTO r_id;
    INSERT INTO _fx VALUES ('extract_b', r_id);

    -- jC：纯解析，旧名，无绑定
    INSERT INTO results (tenant_id, job_id, sample_key, data, updated_at) VALUES (v_tenant, j_c, 'parse', v_old, '2020-01-01 00:00:00+00') RETURNING id INTO r_id;
    INSERT INTO _fx VALUES ('parse_c', r_id);

    -- jD：失败的任务，形状异常的旧名解析，已绑定
    INSERT INTO results (tenant_id, job_id, sample_key, data, updated_at) VALUES (v_tenant, j_d, 'parse', v_stray, '2020-01-01 00:00:00+00') RETURNING id INTO r_id;
    INSERT INTO _fx VALUES ('parse_d', r_id);
    UPDATE processing_jobs SET parse_result_id = r_id WHERE job_id = j_d;

    -- jZ：解析里没有旧名；抽取结果里恰好有旧名字面量，不能被当成旧数据
    INSERT INTO results (tenant_id, job_id, sample_key, data, updated_at) VALUES (v_tenant, j_z, 'parse', v_new, '2020-01-01 00:00:00+00') RETURNING id INTO r_id;
    INSERT INTO _fx VALUES ('parse_z', r_id);
    UPDATE processing_jobs SET parse_result_id = r_id WHERE job_id = j_z;
    INSERT INTO results (tenant_id, job_id, sample_key, data, updated_at) VALUES (v_tenant, j_z, 'extract', v_old, '2020-01-01 00:00:00+00') RETURNING id INTO r_id;
    INSERT INTO _fx VALUES ('extract_z', r_id);

    -- 不是数组的 pages：不是旧名数据，必须保留。
    INSERT INTO results (tenant_id, sample_key, data, updated_at) VALUES (v_tenant, 'parse', '{"pages": "not-an-array"}', '2020-01-01 00:00:00+00') RETURNING id INTO r_id;
    INSERT INTO _fx VALUES ('parse_notarray', r_id);

    -- 只含 figure / 只含 formula 的解析（无任务）：三个旧名里任何一个都算旧数据。
    INSERT INTO results (tenant_id, sample_key, data) VALUES (v_tenant, 'parse', '{"pages": [{"page_no": 1, "blocks": [{"id": "b", "type": "figure"}]}]}') RETURNING id INTO r_id;
    INSERT INTO _fx VALUES ('parse_figure_only', r_id);
    INSERT INTO results (tenant_id, sample_key, data) VALUES (v_tenant, 'parse', '{"pages": [{"page_no": 1, "blocks": [{"id": "b", "type": "formula"}]}]}') RETURNING id INTO r_id;
    INSERT INTO _fx VALUES ('parse_formula_only', r_id);

    -- 质量快照：jA/jB 各有解析与抽取快照；jZ 的抽取快照没有解析；两个无任务的孤立快照（旧名/原名各一）
    INSERT INTO quality_parse_artifacts (job_id, tenant_id, snapshot) VALUES (j_a, v_tenant, v_old), (j_b, v_tenant, v_new);
    INSERT INTO quality_extract_artifacts (job_id, tenant_id, snapshot) VALUES
        (j_a, v_tenant, jsonb_build_object('job', jsonb_build_object('note', 'x'), 'parse', v_old, 'trusted_execution', true)),
        (j_b, v_tenant, jsonb_build_object('parse', v_new)),
        (j_z, v_tenant, jsonb_build_object('parse', NULL::jsonb, 'result', v_old));
    INSERT INTO _fx VALUES ('orphan_old', gen_random_uuid()), ('orphan_new', gen_random_uuid());
    INSERT INTO quality_parse_artifacts (job_id, tenant_id, snapshot)
    VALUES ((SELECT id FROM _fx WHERE name = 'orphan_old'), v_tenant, v_old), ((SELECT id FROM _fx WHERE name = 'orphan_new'), v_tenant, v_new);
    INSERT INTO quality_extract_artifacts (job_id, tenant_id, snapshot)
    VALUES ((SELECT id FROM _fx WHERE name = 'orphan_old'), v_tenant, jsonb_build_object('parse', v_old)),
           ((SELECT id FROM _fx WHERE name = 'orphan_new'), v_tenant, jsonb_build_object('parse', v_new));
END $$;
