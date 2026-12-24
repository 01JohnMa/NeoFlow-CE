-- 并发受理用例的前置数据。租户按 code = 'extract-admission-race' 查；每个场景 per_scenario 份文档。
-- R1 / R2 的文档内容相同（同一份文件的并发提交）；R3 / R5 内容各不相同，只有幂等键或什么都不关联它们。
-- psql -v scenarios=R1,R2,R3,R5 -v per_scenario=6 -f 本文件

SET gate.scenarios TO :'scenarios';
SET gate.per_scenario TO :'per_scenario';

INSERT INTO tenants (name, code) VALUES ('extract-admission-race', 'extract-admission-race');

CREATE TABLE _gate_extract_admission_docs (
    scenario text NOT NULL,
    idx int NOT NULL,
    user_id uuid NOT NULL,
    doc_id uuid NOT NULL,
    PRIMARY KEY (scenario, idx)
);
-- 每个竞争会话把自己的受理结果记在这里；核对见 extract_admission_race_verify.sql
CREATE TABLE _gate_extract_admission_results (
    scenario text NOT NULL,
    idx int NOT NULL,
    status text,
    reason text,
    job_id uuid,
    document_id uuid,
    PRIMARY KEY (scenario, idx)
);

DO $$
DECLARE
    v_tenant uuid := (SELECT id FROM tenants WHERE code = 'extract-admission-race');
    v_user uuid := gen_random_uuid();
    v_scenario text;
    v_idx int;
    v_doc uuid;
BEGIN
    FOREACH v_scenario IN ARRAY string_to_array(current_setting('gate.scenarios'), ',') LOOP
        FOR v_idx IN 1 .. current_setting('gate.per_scenario')::int LOOP
            INSERT INTO documents (file_name, file_path, tenant_id, user_id, content_hash)
            VALUES (
                v_scenario || '-' || v_idx || '.pdf',
                '/tmp/extract-admission-race/' || v_scenario || '-' || v_idx || '.pdf',
                v_tenant, v_user,
                CASE WHEN v_scenario IN ('R1', 'R2') THEN 'same-content-' || v_scenario
                     ELSE 'content-' || v_scenario || '-' || v_idx END
            ) RETURNING id INTO v_doc;
            INSERT INTO _gate_extract_admission_docs VALUES (v_scenario, v_idx, v_user, v_doc);
        END LOOP;
    END LOOP;
END $$;
