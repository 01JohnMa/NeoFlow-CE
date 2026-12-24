-- Atomic first-request skeleton registration. No model call; existing Jobs unaffected.
CREATE TABLE IF NOT EXISTS public.caller_configuration_registry (
 tenant_id uuid NOT NULL REFERENCES public.tenants(id),
 contract_hash text NOT NULL CHECK(contract_hash ~ '^[0-9a-f]{64}$'),
 configuration_id uuid NOT NULL REFERENCES public.configurations(id) ON DELETE CASCADE,
 base_revision_id uuid NOT NULL REFERENCES public.configuration_revisions(id) ON DELETE CASCADE,
 caller_contract jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(tenant_id,contract_hash)
);
ALTER TABLE public.caller_configuration_registry ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.caller_configuration_registry FROM PUBLIC,anon,authenticated;
CREATE OR REPLACE FUNCTION public.register_caller_configuration(
 p_tenant uuid,p_actor uuid,p_contract_hash text,p_definition jsonb,p_contract jsonb
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE v_project uuid;v_config uuid;v_revision uuid;v_existing caller_configuration_registry%ROWTYPE;
BEGIN
 IF p_tenant IS NULL OR p_contract_hash !~ '^[0-9a-f]{64}$'
 OR jsonb_typeof(p_definition->'data_schema'->'properties') IS DISTINCT FROM 'object'
 OR p_definition->'data_schema'->'properties'='{}'::jsonb THEN
  RAISE EXCEPTION 'invalid trusted caller contract' USING ERRCODE='22023';
 END IF;
 -- RPC callable only by service_role; authenticated tenant was resolved by API.
 -- Same tenant lock also serializes creation of its default project.
 PERFORM pg_advisory_xact_lock(hashtextextended(p_tenant::text,0));
 SELECT * INTO v_existing FROM caller_configuration_registry WHERE tenant_id=p_tenant AND contract_hash=p_contract_hash;
 IF FOUND THEN
  RETURN jsonb_build_object('configuration_id',v_existing.configuration_id,'base_revision_id',v_existing.base_revision_id);
 END IF;
 SELECT id INTO v_project FROM projects WHERE tenant_id=p_tenant AND is_default;
 IF NOT FOUND THEN
  INSERT INTO projects(tenant_id,name,is_default) VALUES(p_tenant,'默认项目',true) RETURNING id INTO v_project;
 END IF;
 INSERT INTO configurations(tenant_id,project_id,name,code,type,status,draft_definition,created_by,accepts_caller_field_set)
 VALUES(p_tenant,v_project,'自动字段模板','AUTO_'||substr(p_contract_hash,1,40),'extract','published',p_definition,p_actor,true)
 RETURNING id INTO v_config;
 INSERT INTO configuration_revisions(configuration_id,revision_number,definition,created_by,published_at)
 VALUES(v_config,1,p_definition,p_actor,now()) RETURNING id INTO v_revision;
 UPDATE configurations SET current_revision_id=v_revision WHERE id=v_config;
 INSERT INTO caller_configuration_registry VALUES(p_tenant,p_contract_hash,v_config,v_revision,p_contract,now());
 RETURN jsonb_build_object('configuration_id',v_config,'base_revision_id',v_revision);
END $$;
REVOKE ALL ON FUNCTION public.register_caller_configuration(uuid,uuid,text,jsonb,jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.register_caller_configuration(uuid,uuid,text,jsonb,jsonb) TO service_role;
