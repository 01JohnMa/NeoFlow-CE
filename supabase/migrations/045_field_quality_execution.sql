CREATE TABLE field_quality_evaluator_versions(version text NOT NULL,scorer_sha256 text NOT NULL,enabled boolean NOT NULL DEFAULT false,PRIMARY KEY(version,scorer_sha256));
ALTER TABLE field_quality_evaluator_versions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON field_quality_evaluator_versions FROM PUBLIC,anon,authenticated,service_role;
INSERT INTO field_quality_evaluator_versions VALUES('recorded-quality-v1','fb7df2685706d67fcf54b2a135606804a0565fd5a79b869a702aeb938a81059c',true);
-- Internally produced evaluation reports; ordinary callers cannot self-attest success.
CREATE TABLE quality_parse_artifacts(job_id uuid PRIMARY KEY,tenant_id uuid NOT NULL,snapshot jsonb NOT NULL);
CREATE TABLE quality_extract_artifacts(job_id uuid PRIMARY KEY,tenant_id uuid NOT NULL,snapshot jsonb NOT NULL);
CREATE TABLE field_quality_datasets(id uuid PRIMARY KEY DEFAULT gen_random_uuid(),tenant_id uuid NOT NULL REFERENCES tenants(id),version uuid NOT NULL DEFAULT gen_random_uuid(),kind text NOT NULL CHECK(kind IN ('synthetic','real_verified')),field_path text NOT NULL,minimum_families int CHECK(minimum_families>0),expected_profile_sha256 text,expected_models jsonb NOT NULL DEFAULT '[]',cases jsonb NOT NULL CHECK(jsonb_typeof(cases)='array'));
-- Approval/revocation is separate from immutable dataset content. No public authoring API.
CREATE TABLE field_quality_dataset_authorizations(dataset_id uuid PRIMARY KEY REFERENCES field_quality_datasets(id),approved boolean NOT NULL DEFAULT false);
CREATE TABLE field_quality_reports(id uuid PRIMARY KEY DEFAULT gen_random_uuid(),job_id uuid UNIQUE NOT NULL,tenant_id uuid NOT NULL,candidate_job_id uuid NOT NULL,field_path text NOT NULL,candidate_hash text NOT NULL,dataset_id uuid NOT NULL REFERENCES field_quality_datasets(id),plan jsonb NOT NULL,report jsonb NOT NULL,report_hash text NOT NULL);
ALTER TABLE field_learning_validations ADD COLUMN quality_report_id uuid REFERENCES field_quality_reports(id);
DO $$ DECLARE t text;BEGIN
 FOREACH t IN ARRAY ARRAY['quality_parse_artifacts','quality_extract_artifacts','field_quality_datasets','field_quality_dataset_authorizations','field_quality_reports'] LOOP
 EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',t);
 EXECUTE format('REVOKE ALL ON %I FROM PUBLIC,anon,authenticated,service_role',t);
 END LOOP;
END $$;
CREATE FUNCTION quality_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'quality artifact is immutable'; END $$;
DO $$ DECLARE t text;BEGIN
 FOREACH t IN ARRAY ARRAY['quality_parse_artifacts','quality_extract_artifacts','field_quality_datasets','field_quality_reports'] LOOP
 EXECUTE format('CREATE TRIGGER immutable_quality BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION quality_immutable()',t);
 END LOOP;
END $$;
-- Capture at the privileged commit boundary, not later from mutable Results.
ALTER FUNCTION commit_extract_parse_result(uuid,text,int,jsonb,jsonb) RENAME TO commit_extract_parse_result_before_quality;
REVOKE ALL ON FUNCTION commit_extract_parse_result_before_quality(uuid,text,int,jsonb,jsonb) FROM PUBLIC,anon,authenticated,service_role;
CREATE FUNCTION commit_extract_parse_result(p_job_id uuid,p_worker_id text,p_attempts int,p_parse_data jsonb,p_engine jsonb DEFAULT NULL)
RETURNS TABLE(out_status text,out_parse_result_id uuid,out_reason text) LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE a record;BEGIN
 FOR a IN SELECT * FROM commit_extract_parse_result_before_quality(p_job_id,p_worker_id,p_attempts,p_parse_data,p_engine) LOOP
  IF a.out_status='bound' THEN BEGIN
   INSERT INTO quality_parse_artifacts SELECT p_job_id,tenant_id,p_parse_data FROM processing_jobs WHERE job_id=p_job_id ON CONFLICT DO NOTHING;
  EXCEPTION WHEN OTHERS THEN RAISE WARNING 'quality parse capture unavailable; extraction continues, promotion fails closed';END;END IF;
  RETURN QUERY SELECT a.out_status,a.out_parse_result_id,a.out_reason;
 END LOOP;
END $$;
REVOKE ALL ON FUNCTION commit_extract_parse_result(uuid,text,int,jsonb,jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION commit_extract_parse_result(uuid,text,int,jsonb,jsonb) TO service_role;
ALTER FUNCTION commit_extract_job(uuid,text,int,text,text,jsonb,jsonb) RENAME TO commit_extract_job_before_quality;
REVOKE ALL ON FUNCTION commit_extract_job_before_quality(uuid,text,int,text,text,jsonb,jsonb) FROM PUBLIC,anon,authenticated,service_role;
CREATE FUNCTION commit_extract_job(p_job_id uuid,p_worker_id text,p_attempts int,p_outcome text,p_error text DEFAULT NULL,p_extract_data jsonb DEFAULT NULL,p_engine jsonb DEFAULT NULL)
RETURNS TABLE(out_status text,out_reason text) LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE a record;j processing_jobs%ROWTYPE;BEGIN
 FOR a IN SELECT * FROM commit_extract_job_before_quality(p_job_id,p_worker_id,p_attempts,p_outcome,p_error,p_extract_data,p_engine) LOOP
  IF a.out_status='completed' AND p_outcome='ok' THEN BEGIN
   SELECT * INTO j FROM processing_jobs WHERE job_id=p_job_id;
   INSERT INTO quality_extract_artifacts VALUES(p_job_id,j.tenant_id,jsonb_build_object('job',to_jsonb(j),'result',(SELECT to_jsonb(r) || jsonb_build_object('data',p_extract_data,'engine',p_engine,'job_id',p_job_id,'tenant_id',j.tenant_id) FROM results r WHERE r.job_id=p_job_id AND sample_key='extract'),'storage_consistent',(SELECT r.data=p_extract_data AND r.engine=p_engine AND r.tenant_id=j.tenant_id FROM results r WHERE r.job_id=p_job_id AND sample_key='extract'),'parse',(SELECT snapshot FROM quality_parse_artifacts WHERE job_id=p_job_id),'document_hash',(SELECT snapshot->'engine'->>'source_document_hash' FROM quality_parse_artifacts WHERE job_id=p_job_id),'trusted_execution',true)) ON CONFLICT DO NOTHING;
  EXCEPTION WHEN OTHERS THEN RAISE WARNING 'quality execution capture unavailable; extraction continues, promotion fails closed';END;END IF;
  RETURN QUERY SELECT a.out_status,a.out_reason;
 END LOOP;
END $$;
REVOKE ALL ON FUNCTION commit_extract_job(uuid,text,int,text,text,jsonb,jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION commit_extract_job(uuid,text,int,text,text,jsonb,jsonb) TO service_role;
CREATE FUNCTION create_field_quality(p_tenant uuid,p_actor uuid,p_candidate uuid,p_path text,p_hash text,p_dataset uuid,p_scorer text) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE d field_quality_datasets%ROWTYPE;c jsonb;training jsonb;cases jsonb;plan jsonb;j uuid=gen_random_uuid();BEGIN
 IF NOT EXISTS(SELECT 1 FROM field_learning_review_grants WHERE tenant_id=p_tenant AND actor_id=p_actor AND can_validate) THEN RAISE EXCEPTION 'quality evaluation unauthorized' USING ERRCODE='42501';END IF;
 SELECT f INTO c FROM field_learning_candidates fc CROSS JOIN LATERAL jsonb_array_elements(fc.candidate->'fields') f WHERE fc.job_id=p_candidate AND fc.tenant_id=p_tenant AND f->>'path'=p_path AND encode(sha256(convert_to(f::text,'UTF8')),'hex')=p_hash;
 IF c IS NULL THEN RAISE EXCEPTION 'candidate scope/version mismatch' USING ERRCODE='42501';END IF;
 IF NOT EXISTS(SELECT 1 FROM field_quality_evaluator_versions WHERE version='recorded-quality-v1' AND scorer_sha256=p_scorer AND enabled) THEN RAISE EXCEPTION 'evaluator version not enabled' USING ERRCODE='42501';END IF;
 SELECT * INTO d FROM field_quality_datasets WHERE id=p_dataset AND tenant_id=p_tenant AND field_path=p_path;
 IF NOT FOUND OR jsonb_array_length(d.cases) NOT BETWEEN 1 AND 100 THEN RAISE EXCEPTION 'dataset scope unavailable' USING ERRCODE='42501';END IF;
 SELECT jsonb_agg(jsonb_build_object('document_hash',s->>'document_hash','family_key',COALESCE(f.family_key,s->>'family_at_freeze',s->>'document_hash'))) INTO training FROM field_learning_batches b CROSS JOIN LATERAL jsonb_array_elements(b.samples) s LEFT JOIN field_learning_families f ON f.tenant_id=p_tenant AND f.document_hash=s->>'document_hash' WHERE b.job_id=p_candidate;
 SELECT jsonb_agg(item || jsonb_build_object('family_key',COALESCE(f.family_key,item->>'family_key',item->>'document_hash'),'record',COALESCE(a.snapshot,'{}'))) INTO cases FROM jsonb_array_elements(d.cases) item LEFT JOIN quality_extract_artifacts a ON a.job_id=(item->>'extract_job_id')::uuid AND a.tenant_id=p_tenant LEFT JOIN field_learning_families f ON f.tenant_id=p_tenant AND f.document_hash=item->>'document_hash';
 plan=jsonb_build_object('evaluator_version','recorded-quality-v1','scorer_sha256',p_scorer,'candidate_job_id',p_candidate,'candidate_hash',p_hash,'candidate_field',c,'field_path',p_path,'dataset_id',d.id,'dataset_version',d.version,'dataset_kind',d.kind,'minimum_families',d.minimum_families,'expected_profile_sha256',d.expected_profile_sha256,'expected_models',d.expected_models,'cases',cases,'training_sources',training,'base_effective_params',(SELECT samples->0->'execution_spec'->'effective_params' FROM field_learning_batches WHERE job_id=p_candidate));
 plan=plan||jsonb_build_object('plan_hash',encode(sha256(convert_to(plan::text,'UTF8')),'hex'));
 INSERT INTO processing_jobs(job_id,status,stage,tenant_id,created_by,execution_spec) VALUES(j,'queued','queued',p_tenant,p_actor,jsonb_build_object('capability','field_quality','spec_version','1','quality_plan',plan));
 RETURN j;
END $$;
CREATE FUNCTION commit_field_quality(p_job uuid,p_worker text,p_attempt int,p_stale_after int,p_report jsonb) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE j processing_jobs%ROWTYPE;p jsonb;BEGIN
 SELECT * INTO j FROM processing_jobs WHERE job_id=p_job FOR UPDATE;p=j.execution_spec->'quality_plan';
 IF NOT FOUND OR j.status<>'processing' OR j.locked_by IS DISTINCT FROM p_worker OR j.attempts IS DISTINCT FROM p_attempt OR j.locked_at IS NULL OR j.locked_at<=now()-make_interval(secs=>GREATEST(p_stale_after,1)) THEN RETURN 'stale_claim';END IF;
 IF j.execution_spec->>'capability'<>'field_quality' OR p_report->>'plan_hash' IS DISTINCT FROM p->>'plan_hash' OR p_report->>'candidate_hash' IS DISTINCT FROM p->>'candidate_hash' OR jsonb_array_length(p_report->'cases') IS DISTINCT FROM jsonb_array_length(p->'cases') THEN RAISE EXCEPTION 'quality report binding mismatch';END IF;
 IF (SELECT array_agg(x->>'case_id' ORDER BY x->>'case_id') FROM jsonb_array_elements(p->'cases') x) IS DISTINCT FROM (SELECT array_agg(x->>'case_id' ORDER BY x->>'case_id') FROM jsonb_array_elements(p_report->'cases') x) THEN RAISE EXCEPTION 'quality cases omitted';END IF;
 INSERT INTO field_quality_reports(job_id,tenant_id,candidate_job_id,field_path,candidate_hash,dataset_id,plan,report,report_hash) VALUES(p_job,j.tenant_id,(p->>'candidate_job_id')::uuid,p->>'field_path',p->>'candidate_hash',(p->>'dataset_id')::uuid,p,p_report,encode(sha256(convert_to(p_report::text,'UTF8')),'hex'));
 UPDATE processing_jobs SET status='completed',stage='completed',progress=100,finished_at=now(),updated_at=now() WHERE job_id=p_job;
 RETURN 'completed';
END $$;
REVOKE ALL ON FUNCTION create_field_quality(uuid,uuid,uuid,text,text,uuid,text),commit_field_quality(uuid,text,int,int,jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION create_field_quality(uuid,uuid,uuid,text,text,uuid,text),commit_field_quality(uuid,text,int,int,jsonb) TO service_role;

CREATE OR REPLACE FUNCTION update_field_learning_claim(p_job uuid,p_worker text,p_attempt int,p_stale_after int,p_error text DEFAULT NULL) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
BEGIN
 UPDATE processing_jobs SET locked_at=CASE WHEN p_error IS NULL THEN now() ELSE locked_at END,
 status=CASE WHEN p_error IS NULL THEN status WHEN p_error='retryable' AND attempts<3 THEN 'queued' ELSE 'failed' END,
 stage=CASE WHEN p_error IS NULL THEN stage WHEN p_error='retryable' AND attempts<3 THEN 'queued' ELSE 'failed' END,
 finished_at=CASE WHEN p_error IS NULL OR (p_error='retryable' AND attempts<3) THEN finished_at ELSE now() END,updated_at=now()
 WHERE job_id=p_job AND status='processing' AND locked_by=p_worker AND attempts=p_attempt
 AND execution_spec->>'capability' IN ('field_learning','field_quality')
 AND locked_at>now()-make_interval(secs=>GREATEST(p_stale_after,1));
 RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION update_field_learning_claim(uuid,text,int,int,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION update_field_learning_claim(uuid,text,int,int,text) TO service_role;
CREATE FUNCTION quality_report_version_allowed(p_report uuid) RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path=public AS $$
 SELECT EXISTS(SELECT 1 FROM field_quality_reports r JOIN field_quality_evaluator_versions v ON v.version=r.report->>'version' AND v.scorer_sha256=r.report->>'scorer_sha256' WHERE r.id=p_report AND v.enabled);
$$;
REVOKE ALL ON FUNCTION quality_report_version_allowed(uuid) FROM PUBLIC,anon,authenticated,service_role;
CREATE FUNCTION quality_report_is_current(p_report uuid,p_tenant uuid,p_job uuid,p_path text,p_hash text) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE r field_quality_reports%ROWTYPE;BEGIN
 SELECT * INTO r FROM field_quality_reports WHERE id=p_report AND tenant_id=p_tenant AND candidate_job_id=p_job AND field_path=p_path AND candidate_hash=p_hash;
 IF NOT FOUND OR r.plan->>'dataset_kind' IS DISTINCT FROM 'real_verified' OR r.report->>'promotion_eligible' IS DISTINCT FROM 'true' OR r.report->>'diagnostic_passed' IS DISTINCT FROM 'true' OR r.report->>'failed_cases' IS DISTINCT FROM '0' OR jsonb_array_length(r.report->'cases')<>jsonb_array_length(r.plan->'cases') OR NOT EXISTS(SELECT 1 FROM field_quality_dataset_authorizations WHERE dataset_id=r.dataset_id AND approved) THEN RETURN false;END IF;
 IF r.plan->>'minimum_families' IS NULL OR (r.plan->>'minimum_families')::int<1 OR EXISTS(SELECT 1 FROM jsonb_array_elements(r.report->'cases') c WHERE c->>'passed' IS DISTINCT FROM 'true') THEN RETURN false;END IF;
 IF NOT EXISTS(SELECT 1 FROM field_learning_candidates c CROSS JOIN LATERAL jsonb_array_elements(c.candidate->'fields') f WHERE c.job_id=p_job AND c.tenant_id=p_tenant AND f->>'path'=p_path AND encode(sha256(convert_to(f::text,'UTF8')),'hex')=p_hash) THEN RETURN false;END IF;
 IF NOT quality_report_version_allowed(p_report) THEN RETURN false;END IF;
 -- Family discoveries can invalidate an old report without rewriting it.
 IF EXISTS(SELECT 1 FROM jsonb_array_elements(r.plan->'cases') v CROSS JOIN jsonb_array_elements(r.plan->'training_sources') t
 LEFT JOIN field_learning_families vf ON vf.tenant_id=p_tenant AND vf.document_hash=v->>'document_hash'
 LEFT JOIN field_learning_families tf ON tf.tenant_id=p_tenant AND tf.document_hash=t->>'document_hash'
 WHERE v->>'document_hash'=t->>'document_hash' OR COALESCE(vf.family_key,v->>'family_key')=COALESCE(tf.family_key,t->>'family_key')) THEN RETURN false;END IF;
 IF (SELECT count(DISTINCT COALESCE(f.family_key,v->>'family_key')) FROM jsonb_array_elements(r.plan->'cases') v LEFT JOIN field_learning_families f ON f.tenant_id=p_tenant AND f.document_hash=v->>'document_hash') < (r.plan->>'minimum_families')::int THEN RETURN false;END IF;
 RETURN true;
END $$;
CREATE OR REPLACE FUNCTION record_field_learning_validation(p_tenant uuid,p_actor uuid,p_job uuid,p_path text,p_hash text,p_proof text,p_passed boolean,p_heldout jsonb) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE report_id uuid;BEGIN
 IF NOT EXISTS(SELECT 1 FROM field_learning_review_grants WHERE tenant_id=p_tenant AND actor_id=p_actor AND can_validate) OR NOT p_passed OR p_proof !~ '^quality-report:[0-9a-f-]{36}$' THEN RAISE EXCEPTION 'internally executed eligible quality report required' USING ERRCODE='42501';END IF;
 report_id=substr(p_proof,16)::uuid;
 IF NOT quality_report_is_current(report_id,p_tenant,p_job,p_path,p_hash) THEN RAISE EXCEPTION 'quality report is missing, synthetic, stale or ineligible' USING ERRCODE='42501';END IF;
 INSERT INTO field_learning_validations(job_id,field_path,validator_id,candidate_hash,proof_ref,passed,heldout_document_hashes,quality_report_id)
 SELECT p_job,p_path,p_actor,p_hash,p_proof,true,(SELECT jsonb_agg(c->>'document_hash') FROM jsonb_array_elements(r.plan->'cases') c),report_id FROM field_quality_reports r WHERE id=report_id
 ON CONFLICT(job_id,field_path,validator_id) DO UPDATE SET candidate_hash=excluded.candidate_hash,proof_ref=excluded.proof_ref,passed=true,heldout_document_hashes=excluded.heldout_document_hashes,quality_report_id=excluded.quality_report_id;
END $$;
CREATE OR REPLACE FUNCTION review_field_learning(p_tenant uuid,p_actor uuid,p_job uuid,p_path text,p_hash text) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE v text;BEGIN
 IF NOT EXISTS(SELECT 1 FROM field_learning_review_grants WHERE tenant_id=p_tenant AND actor_id=p_actor AND can_review) THEN RAISE EXCEPTION 'review policy not authorized' USING ERRCODE='42501';END IF;
 SELECT proof_ref INTO v FROM field_learning_validations val JOIN field_learning_review_grants g ON g.tenant_id=p_tenant AND g.actor_id=val.validator_id AND g.can_validate
 WHERE job_id=p_job AND field_path=p_path AND candidate_hash=p_hash AND passed AND validator_id<>p_actor AND quality_report_id IS NOT NULL AND quality_report_is_current(quality_report_id,p_tenant,p_job,p_path,p_hash) LIMIT 1;
 IF NOT FOUND THEN RAISE EXCEPTION 'independent executed quality report required' USING ERRCODE='42501';END IF;
 INSERT INTO field_learning_reviews VALUES(p_job,p_path,p_actor,v,true) ON CONFLICT(job_id,field_path) DO UPDATE SET reviewer_id=excluded.reviewer_id,validation_id=excluded.validation_id,approved=true;
 RETURN 'approved_pending_publication';
END $$;
CREATE FUNCTION read_field_quality(p_tenant uuid,p_actor uuid,p_job uuid) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE r field_quality_reports%ROWTYPE;BEGIN
 IF NOT EXISTS(SELECT 1 FROM field_learning_review_grants WHERE tenant_id=p_tenant AND actor_id=p_actor AND (can_review OR can_validate)) THEN RAISE EXCEPTION 'quality report read unauthorized' USING ERRCODE='42501';END IF;
 SELECT * INTO r FROM field_quality_reports WHERE job_id=p_job AND tenant_id=p_tenant;
 IF NOT FOUND THEN RAISE EXCEPTION 'quality report unavailable' USING ERRCODE='42501';END IF;
 RETURN jsonb_build_object('id',r.id,'report',r.report,'report_hash',r.report_hash,'currently_eligible',quality_report_is_current(r.id,p_tenant,r.candidate_job_id,r.field_path,r.candidate_hash));
END $$;
REVOKE ALL ON FUNCTION quality_immutable(),quality_report_is_current(uuid,uuid,uuid,text,text),read_field_quality(uuid,uuid,uuid) FROM PUBLIC,anon,authenticated,service_role;
GRANT EXECUTE ON FUNCTION read_field_quality(uuid,uuid,uuid) TO service_role;
