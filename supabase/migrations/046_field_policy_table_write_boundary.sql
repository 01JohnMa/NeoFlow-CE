-- Business authority is configured by approved database administration only.
-- Existing SECURITY DEFINER read/review RPCs remain the backend entrypoints.
REVOKE ALL ON public.field_learning_review_grants, public.approved_field_catalogs FROM service_role;
