from scripts.export_tenant_binding_audit import _require_secure_transport


def test_audit_export_rejects_remote_http() -> None:
    _require_secure_transport("http://127.0.0.1:8099/supabase/rest/v1", allow_insecure=False)
    try:
        _require_secure_transport("http://example.invalid/supabase/rest/v1", allow_insecure=False)
    except SystemExit as exc:
        assert exc.code == 1
    else:
        raise AssertionError("remote http was accepted")
