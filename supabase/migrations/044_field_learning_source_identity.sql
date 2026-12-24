-- Preserve source identity when family tags are added after sampling.
-- Existing duplicate data requires explicit review; never silently delete history.
CREATE UNIQUE INDEX field_learning_sample_source_unique
 ON field_learning_samples(scope_id,(snapshot->>'document_hash'));
CREATE OR REPLACE FUNCTION collect_field_learning(p_job uuid) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE j processing_jobs%ROWTYPE;r results%ROWTYPE;c jsonb;s uuid;d text;family text; frozen jsonb;learning uuid;vbase uuid; source_blocks jsonb;
BEGIN
 SELECT * INTO j FROM processing_jobs WHERE job_id=p_job;
 IF NOT FOUND OR j.status<>'completed' OR j.execution_spec->>'capability'<>'extract' THEN RETURN 'ineligible';END IF;
 c=j.execution_spec->'caller_context';
 IF c IS NULL OR c->>'base_revision_id' IS NULL THEN RETURN 'legacy';END IF;
 vbase=(c->>'base_revision_id')::uuid;
 IF NOT EXISTS(SELECT 1 FROM configuration_revisions cr JOIN configurations cfg ON cfg.id=cr.configuration_id WHERE cr.id=vbase AND cfg.tenant_id=j.tenant_id AND cfg.id=j.configuration_id) THEN RAISE EXCEPTION 'scope ownership mismatch';END IF;
 SELECT * INTO r FROM results WHERE job_id=p_job AND tenant_id=j.tenant_id AND sample_key='extract';
 IF NOT FOUND OR jsonb_typeof(r.data)<>'object' OR NOT EXISTS(SELECT 1 FROM jsonb_each(r.data) f WHERE learning_has_value(f.value) AND j.execution_spec->'effective_params'->'data_schema'->'properties' ? f.key) THEN RETURN 'no_result';END IF;
 SELECT content_hash INTO d FROM documents WHERE id=j.document_ids[1] AND tenant_id=j.tenant_id;
 IF d IS NULL THEN RETURN 'missing_source_hash';END IF;
 SELECT family_key INTO family FROM field_learning_families WHERE tenant_id=j.tenant_id AND document_hash=d;
 family=COALESCE(family,d);
 INSERT INTO field_learning_scopes(tenant_id,base_revision_id,contract_hash,document_kind,rule_baseline)
 VALUES(j.tenant_id,vbase,c->>'caller_contract_hash',COALESCE(c->>'document_kind','unknown'),c->>'rule_baseline') ON CONFLICT DO NOTHING;
 SELECT id INTO s FROM field_learning_scopes WHERE tenant_id=j.tenant_id AND base_revision_id=vbase AND contract_hash=c->>'caller_contract_hash' AND document_kind=COALESCE(c->>'document_kind','unknown') AND rule_baseline=c->>'rule_baseline' FOR UPDATE;
 IF EXISTS(SELECT 1 FROM field_learning_batches WHERE scope_id=s) THEN RETURN 'frozen';END IF;
 IF EXISTS(SELECT 1 FROM field_learning_samples WHERE scope_id=s AND snapshot->>'document_hash'=d) THEN RETURN 'duplicate';END IF;
 SELECT jsonb_agg(block) INTO source_blocks FROM (
 SELECT jsonb_build_object('page',p->'page_no','id',b->'id','text',left(b->>'text',1000)) AS block
 FROM results pr CROSS JOIN LATERAL jsonb_array_elements(pr.data->'pages') p CROSS JOIN LATERAL jsonb_array_elements(p->'blocks') b
 WHERE pr.id=j.parse_result_id AND pr.tenant_id=j.tenant_id AND pr.job_id=p_job AND jsonb_typeof(b->'text')='string'
 LIMIT 12) bounded;
 IF source_blocks IS NULL THEN RETURN 'no_evidence';END IF;
 INSERT INTO field_learning_samples VALUES(s,family,p_job,r.id,jsonb_build_object('job_id',p_job,'result_id',r.id,'parse_result_id',j.parse_result_id,'document_hash',d,'execution_spec',j.execution_spec,'source_blocks',source_blocks,'evidence_window','first_12_blocks_up_to_1000_characters_each','response_summary',(SELECT jsonb_object_agg(f.key,jsonb_build_object('present',learning_has_value(f.value),'type',jsonb_typeof(f.value))) FROM jsonb_each(r.data) f WHERE j.execution_spec->'effective_params'->'data_schema'->'properties' ? f.key))) ON CONFLICT DO NOTHING;
 -- Resolve family membership at freeze time. Earlier samples may have received
 -- a family tag after collection; count independent groups, not stored row keys.
 SELECT jsonb_agg(item ORDER BY item->>'job_id') INTO frozen FROM (
  SELECT item FROM (
   SELECT DISTINCT ON (COALESCE(f.family_key,sm.snapshot->>'document_hash'))
    sm.snapshot || jsonb_build_object('family_at_freeze',COALESCE(f.family_key,sm.snapshot->>'document_hash')) AS item
   FROM field_learning_samples sm LEFT JOIN field_learning_families f
    ON f.tenant_id=j.tenant_id AND f.document_hash=sm.snapshot->>'document_hash'
   WHERE sm.scope_id=s
   ORDER BY COALESCE(f.family_key,sm.snapshot->>'document_hash'),sm.job_id
  ) groups ORDER BY item->>'job_id' LIMIT 5
 ) independent;
 IF COALESCE(jsonb_array_length(frozen),0)<5 THEN RETURN 'collected';END IF;
 learning=gen_random_uuid();
 INSERT INTO processing_jobs(job_id,status,stage,progress,tenant_id,configuration_id,document_ids,execution_spec)
 VALUES(learning,'queued','queued',0,j.tenant_id,j.configuration_id,'{}',jsonb_build_object('capability','field_learning','learning_prompt_version','field-candidate-v1','spec_version','1','scope_id',s,'samples',frozen));
 INSERT INTO field_learning_batches VALUES(s,learning,frozen);
 RETURN 'queued';
END $$;
