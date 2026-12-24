CREATE TABLE approved_field_catalogs(tenant_id uuid REFERENCES tenants(id),configuration_id uuid REFERENCES configurations(id) ON DELETE CASCADE,version uuid PRIMARY KEY DEFAULT gen_random_uuid(),entries jsonb NOT NULL CHECK(jsonb_typeof(entries)='array'),active boolean NOT NULL DEFAULT false);
CREATE UNIQUE INDEX one_active_field_catalog ON approved_field_catalogs(tenant_id,configuration_id) WHERE active;
ALTER TABLE approved_field_catalogs ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON approved_field_catalogs FROM PUBLIC,anon,authenticated;
-- No authoring/activation grant until business review policy is configured.
CREATE FUNCTION get_approved_field_catalog(p_tenant uuid,p_configuration uuid) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE c approved_field_catalogs%ROWTYPE;BEGIN
 IF NOT EXISTS(SELECT 1 FROM configurations WHERE id=p_configuration AND tenant_id=p_tenant) THEN RAISE EXCEPTION 'catalog tenant mismatch' USING ERRCODE='42501';END IF;
 SELECT * INTO c FROM approved_field_catalogs WHERE tenant_id=p_tenant AND configuration_id=p_configuration AND active;
 IF NOT FOUND THEN RETURN '{"entries":[]}'::jsonb;END IF;
 RETURN jsonb_build_object('version',c.version,'entries',c.entries);
END $$;
CREATE FUNCTION get_caller_configuration_contract(p_tenant uuid,p_configuration uuid) RETURNS jsonb LANGUAGE sql SECURITY DEFINER SET search_path=public AS $$
 SELECT caller_contract FROM caller_configuration_registry WHERE tenant_id=p_tenant AND configuration_id=p_configuration;
$$;
REVOKE ALL ON FUNCTION get_approved_field_catalog(uuid,uuid),get_caller_configuration_contract(uuid,uuid) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION get_approved_field_catalog(uuid,uuid),get_caller_configuration_contract(uuid,uuid) TO service_role;
