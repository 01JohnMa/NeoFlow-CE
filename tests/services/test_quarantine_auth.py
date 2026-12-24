"""冲突租户在确认前不能通过用户通道。"""

import pytest

from api.dependencies.auth import get_current_user
from api.exceptions import AuthenticationError


@pytest.mark.asyncio
async def test_quarantined_profile_is_rejected(monkeypatch):
    async def _token(_authorization):
        return "token", "user-1"

    async def _profile(_user_id):
        return {
            "tenant_id": "tenant-1",
            "role": "tenant_admin",
            "display_name": "probe",
            "access_quarantined": True,
            "tenants": {"id": "tenant-1", "code": "default", "name": "default"},
        }

    monkeypatch.setattr("api.dependencies.auth._extract_token_and_user_id", _token)
    monkeypatch.setattr(
        "services.tenant_service.tenant_service.get_user_profile",
        _profile,
    )
    with pytest.raises(AuthenticationError, match="待管理员确认"):
        await get_current_user("Bearer token")
