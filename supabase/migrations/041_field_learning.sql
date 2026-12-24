-- New requests only: frozen caller_context is required. Existing snapshots untouched.
CREATE TABLE field_learning_scopes(
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(),tenant_id uuid NOT NULL REFERENCES tenants(id),
 base_revision_id uuid REFERENCES configuration_revisions(id) ON DELETE SET NULL,contract_hash text NOT NULL,
 document_kind text NOT NULL,rule_baseline text NOT NULL,
 UNIQUE(tenant_id,base_revision_id,contract_hash,document_kind,rule_baseline));
CREATE TABLE field_learning_families(tenant_id uuid NOT NULL REFERENCES tenants(id),document_hash text NOT NULL,family_key text NOT NULL,PRIMARY KEY(tenant_id,document_hash));
CREATE TABLE field_learning_samples(scope_id uuid REFERENCES field_learning_scopes(id),document_key text NOT NULL,job_id uuid NOT NULL REFERENCES processing_jobs(job_id),result_id uuid NOT NULL REFERENCES results(id),snapshot jsonb NOT NULL,PRIMARY KEY(scope_id,document_key),UNIQUE(scope_id,job_id));
CREATE TABLE field_learning_batches(scope_id uuid PRIMARY KEY REFERENCES field_learning_scopes(id),job_id uuid UNIQUE NOT NULL REFERENCES processing_jobs(job_id),samples jsonb NOT NULL);
CREATE TABLE field_learning_candidates(job_id uuid PRIMARY KEY REFERENCES processing_jobs(job_id),tenant_id uuid NOT NULL REFERENCES tenants(id),candidate jsonb NOT NULL,status text NOT NULL DEFAULT 'pending_review' CHECK(status='pending_review'));
CREATE TABLE field_learning_collection_log(job_id uuid PRIMARY KEY REFERENCES processing_jobs(job_id),outcome text NOT NULL,retry_after timestamptz);
CREATE TABLE field_learning_reviews(job_id uuid REFERENCES field_learning_candidates(job_id),field_path text NOT NULL,reviewer_id uuid NOT NULL,validation_id text NOT NULL,approved boolean NOT NULL DEFAULT false,PRIMARY KEY(job_id,field_path));
-- No permission to activate candidates is granted by this migration. Business reviewers
-- and independent-validation policy must be explicitly configured before promotion.
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['field_learning_scopes','field_learning_families','field_learning_samples','field_learning_batches','field_learning_candidates','field_learning_reviews','field_learning_collection_log'] LOOP
 EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',t);
 EXECUTE format('REVOKE ALL ON %I FROM PUBLIC,anon,authenticated',t);
 END LOOP;
END $$;
CREATE FUNCTION learning_has_value(value jsonb) RETURNS boolean LANGUAGE plpgsql IMMUTABLE SET search_path=public AS $$
DECLARE child jsonb;BEGIN
 IF value IS NULL OR value='null'::jsonb THEN RETURN false; END IF;
 IF jsonb_typeof(value)='object' THEN
  FOR child IN SELECT v FROM jsonb_each(value) e(k,v) LOOP IF learning_has_value(child) THEN RETURN true;END IF;END LOOP;RETURN false;
 ELSIF jsonb_typeof(value)='array' THEN
  FOR child IN SELECT v FROM jsonb_array_elements(value) e(v) LOOP IF learning_has_value(child) THEN RETURN true;END IF;END LOOP;RETURN false;
 END IF;
 RETURN jsonb_typeof(value)<>'string' OR length(btrim(value#>>'{}'))>0;
END $$;
REVOKE ALL ON FUNCTION learning_has_value(jsonb) FROM PUBLIC,anon,authenticated;
CREATE FUNCTION collect_field_learning(p_job uuid) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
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
 SELECT jsonb_agg(block) INTO source_blocks FROM (
 SELECT jsonb_build_object('page',p->'page_no','id',b->'id','text',left(b->>'text',1000)) AS block
 FROM results pr CROSS JOIN LATERAL jsonb_array_elements(pr.data->'pages') p CROSS JOIN LATERAL jsonb_array_elements(p->'blocks') b
 WHERE pr.id=j.parse_result_id AND pr.tenant_id=j.tenant_id AND pr.job_id=p_job AND jsonb_typeof(b->'text')='string'
 LIMIT 12) bounded;
 IF source_blocks IS NULL THEN RETURN 'no_evidence';END IF;
 INSERT INTO field_learning_samples VALUES(s,family,p_job,r.id,jsonb_build_object('job_id',p_job,'result_id',r.id,'parse_result_id',j.parse_result_id,'document_hash',d,'execution_spec',j.execution_spec,'source_blocks',source_blocks,'evidence_window','first_12_blocks_up_to_1000_characters_each','response_summary',(SELECT jsonb_object_agg(f.key,jsonb_build_object('present',learning_has_value(f.value),'type',jsonb_typeof(f.value))) FROM jsonb_each(r.data) f WHERE j.execution_spec->'effective_params'->'data_schema'->'properties' ? f.key))) ON CONFLICT DO NOTHING;
 IF (SELECT count(*) FROM field_learning_samples WHERE scope_id=s)<5 THEN RETURN 'collected';END IF;
 SELECT jsonb_agg(snapshot ORDER BY job_id) INTO frozen FROM field_learning_samples WHERE scope_id=s;
 learning=gen_random_uuid();
 INSERT INTO processing_jobs(job_id,status,stage,progress,tenant_id,configuration_id,document_ids,execution_spec)
 VALUES(learning,'queued','queued',0,j.tenant_id,j.configuration_id,'{}',jsonb_build_object('capability','field_learning','learning_prompt_version','field-candidate-v1','spec_version','1','scope_id',s,'samples',frozen));
 INSERT INTO field_learning_batches VALUES(s,learning,frozen);
 RETURN 'queued';
END $$;
CREATE FUNCTION field_learning_after_commit() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE outcome text;
BEGIN
 IF NEW.status='completed' AND OLD.status IS DISTINCT FROM 'completed' THEN
  -- Collection failure must not undo successful extraction. Completed Jobs are the
  -- durable outbox; compensation scans the same idempotent function.
  BEGIN
   outcome=collect_field_learning(NEW.job_id);
   INSERT INTO field_learning_collection_log VALUES(NEW.job_id,outcome,CASE WHEN outcome IN ('missing_source_hash','no_result','no_evidence') THEN now()+interval '1 minute' END) ON CONFLICT DO NOTHING;
  EXCEPTION WHEN OTHERS THEN
   INSERT INTO field_learning_collection_log VALUES(NEW.job_id,'retry',now()+interval '1 minute') ON CONFLICT DO NOTHING;
  END;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER collect_field_learning_after_commit AFTER UPDATE OF status ON processing_jobs FOR EACH ROW EXECUTE FUNCTION field_learning_after_commit();
CREATE FUNCTION compensate_field_learning(p_limit int DEFAULT 100) RETURNS int LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE j record;n int=0;outcome text;BEGIN
 FOR j IN SELECT job_id FROM processing_jobs WHERE status='completed' AND execution_spec->'caller_context' IS NOT NULL AND NOT EXISTS(SELECT 1 FROM field_learning_collection_log l WHERE l.job_id=processing_jobs.job_id AND (l.retry_after IS NULL OR l.retry_after>now())) ORDER BY COALESCE((SELECT l.retry_after FROM field_learning_collection_log l WHERE l.job_id=processing_jobs.job_id),'-infinity'::timestamptz),updated_at LIMIT LEAST(GREATEST(p_limit,1),1000) LOOP
  BEGIN
   outcome=collect_field_learning(j.job_id);
   INSERT INTO field_learning_collection_log VALUES(j.job_id,outcome,CASE WHEN outcome IN ('missing_source_hash','no_result','no_evidence') THEN now()+interval '1 minute' END) ON CONFLICT(job_id) DO UPDATE SET outcome=excluded.outcome,retry_after=excluded.retry_after;
  EXCEPTION WHEN OTHERS THEN
   INSERT INTO field_learning_collection_log VALUES(j.job_id,'retry',now()+interval '1 minute') ON CONFLICT(job_id) DO UPDATE SET retry_after=excluded.retry_after;
  END;n=n+1;
 END LOOP;RETURN n;
END $$;
CREATE FUNCTION commit_field_learning(p_job uuid,p_worker text,p_attempt int,p_candidate jsonb,p_stale_after int) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE j processing_jobs%ROWTYPE;BEGIN
 SELECT * INTO j FROM processing_jobs WHERE job_id=p_job FOR UPDATE;
 IF NOT FOUND OR j.status<>'processing' OR j.locked_by IS DISTINCT FROM p_worker OR j.attempts IS DISTINCT FROM p_attempt OR j.locked_at IS NULL OR j.locked_at <= now()-make_interval(secs=>GREATEST(p_stale_after,1)) THEN RETURN 'stale_claim';END IF;
 IF j.execution_spec->>'capability'<>'field_learning' OR NOT EXISTS(SELECT 1 FROM field_learning_batches WHERE job_id=p_job) THEN RAISE EXCEPTION 'invalid learning job';END IF;
 INSERT INTO field_learning_candidates(job_id,tenant_id,candidate) VALUES(p_job,j.tenant_id,p_candidate);
 UPDATE processing_jobs SET status='completed',stage='completed',progress=100,finished_at=now(),updated_at=now() WHERE job_id=p_job;
 RETURN 'completed';END $$;
REVOKE ALL ON FUNCTION collect_field_learning(uuid),field_learning_after_commit(),compensate_field_learning(int),commit_field_learning(uuid,text,int,jsonb,int) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION collect_field_learning(uuid),compensate_field_learning(int),commit_field_learning(uuid,text,int,jsonb,int) TO service_role;

-- Same processing_jobs lease; expiry checked on the server before renew or failure.
CREATE FUNCTION update_field_learning_claim(p_job uuid,p_worker text,p_attempt int,p_stale_after int,p_error text DEFAULT NULL) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
BEGIN
 UPDATE processing_jobs SET locked_at=CASE WHEN p_error IS NULL THEN now() ELSE locked_at END,
 status=CASE WHEN p_error IS NULL THEN status WHEN p_error='retryable' AND attempts<3 THEN 'queued' ELSE 'failed' END,
 stage=CASE WHEN p_error IS NULL THEN stage WHEN p_error='retryable' AND attempts<3 THEN 'queued' ELSE 'failed' END,
 finished_at=CASE WHEN p_error IS NULL OR (p_error='retryable' AND attempts<3) THEN finished_at ELSE now() END,updated_at=now()
 WHERE job_id=p_job AND status='processing' AND locked_by=p_worker AND attempts=p_attempt
 AND execution_spec->>'capability'='field_learning'
 AND locked_at>now()-make_interval(secs=>GREATEST(p_stale_after,1));
 RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION update_field_learning_claim(uuid,text,int,int,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION update_field_learning_claim(uuid,text,int,int,text) TO service_role;
