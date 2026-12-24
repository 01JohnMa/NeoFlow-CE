"""create_user 不得把 service-role 发到远程明文 HTTP。"""

import pytest

from scripts.create_user import _require_secure_transport


def test_localhost_http_is_allowed() -> None:
    _require_secure_transport("http://127.0.0.1:8099/supabase/rest/v1", allow_insecure=False)
    _require_secure_transport("http://localhost:3002", allow_insecure=False)


def test_remote_https_is_allowed() -> None:
    _require_secure_transport("https://example.invalid/supabase/rest/v1", allow_insecure=False)


def test_remote_http_is_refused_unless_explicit() -> None:
    with pytest.raises(SystemExit) as caught:
        _require_secure_transport("http://example.invalid/supabase/rest/v1", allow_insecure=False)
    assert caught.value.code == 1
    _require_secure_transport("http://example.invalid/supabase/rest/v1", allow_insecure=True)
