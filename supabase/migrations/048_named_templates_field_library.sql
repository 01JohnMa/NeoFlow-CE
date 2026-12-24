-- ADR-0032：调用方模板按名称登记；同键字段继承模板说明，新字段与写法不同的字段记入模板字段库。
-- 只建新表和两个 service_role 函数；已有配置、版本和任务都不改。

CREATE TABLE IF NOT EXISTS public.template_field_library (
 configuration_id uuid NOT NULL REFERENCES public.configurations(id) ON DELETE CASCADE,
 tenant_id uuid NOT NULL REFERENCES public.tenants(id),
 path text NOT NULL CHECK (path LIKE '/properties/%'),
 shape_sha256 text NOT NULL CHECK (shape_sha256 ~ '^[0-9a-f]{64}$'),
 labels text[] NOT NULL,
 node jsonb NOT NULL CHECK (jsonb_typeof(node) = 'object'),
 reason text NOT NULL CHECK (reason IN ('new_field','unknown_standard','type_conflict','label_conflict','option_conflict')),
 first_job_id uuid NOT NULL,
 last_job_id uuid NOT NULL,
 seen_count integer NOT NULL DEFAULT 1 CHECK (seen_count >= 1),
 first_seen_at timestamptz NOT NULL DEFAULT now(),
 last_seen_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY (configuration_id, path, shape_sha256)
);
ALTER TABLE public.template_field_library ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.template_field_library FROM PUBLIC, anon, authenticated;

CREATE OR REPLACE FUNCTION public.register_named_caller_configuration(
 p_tenant uuid, p_actor uuid, p_code text, p_definition jsonb
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE v_project uuid; v_config uuid; v_revision uuid; v_existing configurations%ROWTYPE;
BEGIN
 IF p_tenant IS NULL OR p_code IS NULL OR p_code = '' OR btrim(p_code) <> p_code OR length(p_code) > 50
 OR left(p_code, 5) = 'AUTO_'
 OR jsonb_typeof(p_definition->'data_schema'->'properties') IS DISTINCT FROM 'object'
 OR p_definition->'data_schema'->'properties' = '{}'::jsonb THEN
  RAISE EXCEPTION 'invalid named caller template' USING ERRCODE='22023';
 END IF;
 -- 与 register_caller_configuration 同一把租户锁：同编码并发首请求只登记一个
 PERFORM pg_advisory_xact_lock(hashtextextended(p_tenant::text, 0));
 SELECT * INTO v_existing FROM configurations WHERE tenant_id = p_tenant AND code = p_code;
 IF FOUND THEN
  RETURN jsonb_build_object('configuration_id', v_existing.id, 'revision_id', v_existing.current_revision_id,
                            'status', v_existing.status, 'type', v_existing.type, 'created', false);
 END IF;
 SELECT id INTO v_project FROM projects WHERE tenant_id = p_tenant AND is_default;
 IF NOT FOUND THEN
  INSERT INTO projects(tenant_id, name, is_default) VALUES (p_tenant, '默认项目', true) RETURNING id INTO v_project;
 END IF;
 INSERT INTO configurations(tenant_id, project_id, name, code, type, status, draft_definition, created_by, accepts_caller_field_set)
 VALUES (p_tenant, v_project, p_code, p_code, 'extract', 'published', p_definition, p_actor, true)
 RETURNING id INTO v_config;
 INSERT INTO configuration_revisions(configuration_id, revision_number, definition, created_by, published_at)
 VALUES (v_config, 1, p_definition, p_actor, now()) RETURNING id INTO v_revision;
 UPDATE configurations SET current_revision_id = v_revision WHERE id = v_config;
 RETURN jsonb_build_object('configuration_id', v_config, 'revision_id', v_revision,
                           'status', 'published', 'type', 'extract', 'created', true);
END $$;
REVOKE ALL ON FUNCTION public.register_named_caller_configuration(uuid, uuid, text, jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.register_named_caller_configuration(uuid, uuid, text, jsonb) TO service_role;

CREATE OR REPLACE FUNCTION public.record_template_field_library(
 p_tenant uuid, p_configuration uuid, p_job uuid, p_rows jsonb
) RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE v_row jsonb; v_count integer := 0;
BEGIN
 IF p_tenant IS NULL OR p_configuration IS NULL OR p_job IS NULL OR jsonb_typeof(p_rows) IS DISTINCT FROM 'array' THEN
  RAISE EXCEPTION 'invalid template field rows' USING ERRCODE='22023';
 END IF;
 IF NOT EXISTS (SELECT 1 FROM configurations WHERE id = p_configuration AND tenant_id = p_tenant) THEN
  RAISE EXCEPTION 'configuration not in tenant' USING ERRCODE='42501';
 END IF;
 FOR v_row IN SELECT * FROM jsonb_array_elements(p_rows) LOOP
  INSERT INTO template_field_library(configuration_id, tenant_id, path, shape_sha256, labels, node, reason,
                                     first_job_id, last_job_id)
  VALUES (p_configuration, p_tenant, v_row->>'path', v_row->>'shape_sha256', ARRAY[v_row->>'label'],
          v_row->'node', v_row->>'reason', p_job, p_job)
  ON CONFLICT (configuration_id, path, shape_sha256) DO UPDATE SET
   seen_count = template_field_library.seen_count + 1,
   last_job_id = EXCLUDED.last_job_id,
   last_seen_at = now(),
   reason = EXCLUDED.reason,
   labels = CASE WHEN EXCLUDED.labels[1] = ANY(template_field_library.labels) THEN template_field_library.labels
                 ELSE template_field_library.labels || EXCLUDED.labels END;
  v_count := v_count + 1;
 END LOOP;
 RETURN v_count;
END $$;
REVOKE ALL ON FUNCTION public.record_template_field_library(uuid, uuid, uuid, jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_template_field_library(uuid, uuid, uuid, jsonb) TO service_role;

SELECT pg_notify('pgrst', 'reload schema');
