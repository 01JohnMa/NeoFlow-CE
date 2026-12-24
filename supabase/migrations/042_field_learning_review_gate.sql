-- Policy starts empty: technical admin status alone does not select business reviewers.
CREATE TABLE field_learning_review_grants(tenant_id uuid REFERENCES tenants(id),actor_id uuid NOT NULL,can_review boolean NOT NULL DEFAULT false,can_validate boolean NOT NULL DEFAULT false,PRIMARY KEY(tenant_id,actor_id));
CREATE TABLE field_learning_validations(job_id uuid REFERENCES field_learning_candidates(job_id),field_path text NOT NULL,validator_id uuid NOT NULL,candidate_hash text NOT NULL,proof_ref text NOT NULL,passed boolean NOT NULL,heldout_document_hashes jsonb NOT NULL,PRIMARY KEY(job_id,field_path,validator_id));
ALTER TABLE field_learning_review_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE field_learning_validations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON field_learning_review_grants,field_learning_validations FROM PUBLIC,anon,authenticated;
CREATE FUNCTION record_field_learning_validation(p_tenant uuid,p_actor uuid,p_job uuid,p_path text,p_hash text,p_proof text,p_passed boolean,p_heldout jsonb) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
BEGIN
 IF NOT EXISTS(SELECT 1 FROM field_learning_review_grants WHERE tenant_id=p_tenant AND actor_id=p_actor AND can_validate) THEN RAISE EXCEPTION 'validation policy not authorized' USING ERRCODE='42501';END IF;
 IF NOT EXISTS(SELECT 1 FROM field_learning_candidates c CROSS JOIN LATERAL jsonb_array_elements(c.candidate->'fields') f WHERE c.job_id=p_job AND c.tenant_id=p_tenant AND f->>'path'=p_path AND encode(sha256(convert_to(f::text,'UTF8')),'hex')=p_hash) OR p_proof IS NULL OR length(p_proof)<1 THEN RAISE EXCEPTION 'invalid validation scope/hash';END IF;
 IF jsonb_typeof(p_heldout) IS DISTINCT FROM 'array' OR jsonb_array_length(p_heldout) NOT BETWEEN 1 AND 100 THEN RAISE EXCEPTION 'heldout document hashes required';END IF;
 IF EXISTS(SELECT 1 FROM jsonb_array_elements(p_heldout) h WHERE jsonb_typeof(h)<>'string' OR length(btrim(h#>>'{}'))=0) OR EXISTS(SELECT 1 FROM field_learning_batches b CROSS JOIN LATERAL jsonb_array_elements(b.samples) s CROSS JOIN LATERAL jsonb_array_elements_text(p_heldout) h WHERE b.job_id=p_job AND s->>'document_hash'=h) THEN RAISE EXCEPTION 'validation must use independent documents' USING ERRCODE='42501';END IF;
 INSERT INTO field_learning_validations VALUES(p_job,p_path,p_actor,p_hash,p_proof,p_passed,p_heldout) ON CONFLICT(job_id,field_path,validator_id) DO UPDATE SET candidate_hash=excluded.candidate_hash,proof_ref=excluded.proof_ref,passed=excluded.passed,heldout_document_hashes=excluded.heldout_document_hashes;
END $$;
CREATE FUNCTION review_field_learning(p_tenant uuid,p_actor uuid,p_job uuid,p_path text,p_hash text) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE v text;BEGIN
 IF NOT EXISTS(SELECT 1 FROM field_learning_review_grants WHERE tenant_id=p_tenant AND actor_id=p_actor AND can_review) THEN RAISE EXCEPTION 'review policy not authorized' USING ERRCODE='42501';END IF;
 IF NOT EXISTS(SELECT 1 FROM field_learning_candidates c CROSS JOIN LATERAL jsonb_array_elements(c.candidate->'fields') f WHERE c.job_id=p_job AND c.tenant_id=p_tenant AND f->>'path'=p_path AND encode(sha256(convert_to(f::text,'UTF8')),'hex')=p_hash) THEN RAISE EXCEPTION 'candidate tenant/path/hash mismatch' USING ERRCODE='42501';END IF;
 SELECT proof_ref INTO v FROM field_learning_validations WHERE job_id=p_job AND field_path=p_path AND candidate_hash=p_hash AND passed AND validator_id<>p_actor LIMIT 1;
 IF NOT FOUND THEN RAISE EXCEPTION 'independent validation required' USING ERRCODE='42501';END IF;
 INSERT INTO field_learning_reviews VALUES(p_job,p_path,p_actor,v,true) ON CONFLICT(job_id,field_path) DO NOTHING;
 RETURN 'approved_pending_publication';
END $$;
REVOKE ALL ON FUNCTION record_field_learning_validation(uuid,uuid,uuid,text,text,text,boolean,jsonb),review_field_learning(uuid,uuid,uuid,text,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION record_field_learning_validation(uuid,uuid,uuid,text,text,text,boolean,jsonb),review_field_learning(uuid,uuid,uuid,text,text) TO service_role;
CREATE FUNCTION read_field_learning_candidate(p_tenant uuid,p_actor uuid,p_job uuid) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE result jsonb;BEGIN
 IF NOT EXISTS(SELECT 1 FROM field_learning_review_grants WHERE tenant_id=p_tenant AND actor_id=p_actor AND (can_review OR can_validate)) THEN RAISE EXCEPTION 'review policy not authorized' USING ERRCODE='42501';END IF;
 SELECT c.candidate || jsonb_build_object('fields',(SELECT jsonb_agg(f || jsonb_build_object('candidate_hash',encode(sha256(convert_to(f::text,'UTF8')),'hex'))) FROM jsonb_array_elements(c.candidate->'fields') f)) INTO result FROM field_learning_candidates c WHERE c.job_id=p_job AND c.tenant_id=p_tenant;
 IF result IS NULL THEN RAISE EXCEPTION 'candidate unavailable' USING ERRCODE='42501';END IF;
 RETURN result;
END $$;
REVOKE ALL ON FUNCTION read_field_learning_candidate(uuid,uuid,uuid) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION read_field_learning_candidate(uuid,uuid,uuid) TO service_role;
