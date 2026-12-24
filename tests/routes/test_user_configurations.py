"""Normal users can discover executable configurations without admin access."""

from unittest.mock import AsyncMock, patch

import pytest

from tests.conftest import TENANT_ID


def test_user_lists_only_own_published_extract_metadata(client):
    own = {
        "id": "config-1", "name": "立项基本信息", "code": "project_info",
        "tenant_id": TENANT_ID, "type": "extract", "status": "published",
        "current_revision_id": "revision-1", "draft_definition": {"private": True},
    }
    rows = [
        own,
        {**own, "id": "other-tenant", "tenant_id": "other"},
        {**own, "id": "draft", "status": "draft"},
        {**own, "id": "no-revision", "current_revision_id": None},
        {**own, "id": "no-code", "code": None},
    ]
    with patch("api.routes.tenants.configuration_service.list_configurations", new_callable=AsyncMock, return_value=rows) as listing:
        response = client.get("/api/tenants/me/templates?tenant_id=other")

    assert response.status_code == 200
    assert response.json() == [{"id": "config-1", "name": "立项基本信息", "code": "project_info"}]
    listing.assert_awaited_once_with(tenant_id=TENANT_ID, status="published", type="extract")


def test_user_list_requires_authentication(unauth_client):
    assert unauth_client.get("/api/tenants/me/templates").status_code == 401


def test_user_without_tenant_cannot_enumerate_configurations(client):
    from api.dependencies.auth import CurrentUser
    from api.main import app
    from api.routes.tenants import get_current_user

    app.dependency_overrides[get_current_user] = lambda: CurrentUser(user_id="user", token="test", tenant_id=None, role="user")
    with patch("api.routes.tenants.configuration_service.list_configurations", new_callable=AsyncMock) as listing:
        response = client.get("/api/tenants/me/templates")

    assert response.status_code == 200
    assert response.json() == []
    listing.assert_not_awaited()


@pytest.mark.parametrize("kind", ["classify", "split", "review"])
def test_sorting_templates_are_listed_with_their_rules(client, kind):
    rules = {"categories": [{"name": "发票", "description": None}], "instructions": None}
    row = {
        "id": "config-1", "name": "票据", "code": "receipts", "tenant_id": TENANT_ID,
        "type": kind, "status": "published", "current_revision_id": "revision-1",
    }
    with patch("api.routes.tenants.configuration_service.list_configurations",
               new_callable=AsyncMock, return_value=[row]) as listing, \
         patch("api.routes.tenants.configuration_service.get_revision",
               new_callable=AsyncMock, return_value={"definition": {kind: rules}}):
        response = client.get(f"/api/tenants/me/templates?type={kind}")

    assert response.json() == [{"id": "config-1", "name": "票据", "code": "receipts", "rules": rules}]
    listing.assert_awaited_once_with(tenant_id=TENANT_ID, status="published", type=kind)


def test_other_configuration_types_cannot_be_listed(client):
    assert client.get("/api/tenants/me/templates?type=parse").status_code == 422
