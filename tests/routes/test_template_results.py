"""结果表接口：一个模板下每份文档最近一次抽取。

PostgREST 换成内存表，只实现查询用到的过滤、排序和分页语义。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from api.dependencies.auth import CurrentUser, get_current_user
from api.main import app
from tests.conftest import TENANT_ID, USER_ID

OTHER_TENANT = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
OTHER_USER = "22222222-2222-4222-8222-222222222222"
URL = "/api/tenants/me/templates/invoice/results"


class _Query:
    def __init__(self, rows, log):
        self.rows, self.log, self.orders, self.window = list(rows), log, [], None

    def select(self, columns):
        self.columns = columns.split(",")
        return self

    def eq(self, field, value):
        self.rows = [row for row in self.rows if row.get(field) == value]
        return self

    def in_(self, field, values):
        self.log.append(len(values))
        self.rows = [row for row in self.rows if row.get(field) in set(values)]
        return self

    def order(self, field, desc=False):
        self.orders.append((field, desc))
        return self

    def range(self, start, end):
        self.window = (start, end)
        return self

    def execute(self):
        rows = self.rows
        for field, desc in reversed(self.orders):
            rows = sorted(rows, key=lambda row: row[field], reverse=desc)
        start, end = self.window or (0, len(rows))
        rows = rows[start:end + 1][:1000]
        return SimpleNamespace(data=[{key: row.get(key) for key in self.columns} for row in rows])


class _Db:
    def __init__(self):
        self.tables = {"processing_jobs": [], "documents": [], "results": []}
        self.in_sizes = []

    def table(self, name):
        return _Query(self.tables[name], self.in_sizes)

    def job(self, job_id, document_id, *, minute=0, status="completed", user=USER_ID,
            tenant=TENANT_ID, revision="rev-1", data=None):
        self.tables["processing_jobs"].append({
            "job_id": job_id, "document_ids": [document_id], "status": status,
            "created_at": f"2026-01-01T00:{minute:02d}:00+00:00", "error": None,
            "created_by": user, "tenant_id": tenant, "configuration_revision_id": revision,
        })
        if data is not None:
            self.tables["results"].append(
                {"job_id": job_id, "data": data, "tenant_id": tenant, "sample_key": "extract"}
            )
        if not any(row["id"] == document_id for row in self.tables["documents"]):
            self.document(document_id, f"{document_id}.pdf", tenant=tenant)

    def document(self, document_id, name, tenant=TENANT_ID):
        self.tables["documents"].append({"id": document_id, "tenant_id": tenant, "original_file_name": name})


@pytest.fixture
def db():
    fake = _Db()
    resolve = AsyncMock(side_effect=lambda tenant, key: {"id": "cfg-1"} if key == "invoice" else None)
    with patch("services.template_results.supabase_service", SimpleNamespace(client=fake)), \
         patch("api.routes.tenants.configuration_service.resolve_extraction_configuration", resolve), \
         patch("services.template_results.configuration_service.list_revision_ids",
               AsyncMock(return_value=["rev-1", "rev-2"])):
        yield fake


def _as(role):
    async def current_user():
        return CurrentUser(user_id=USER_ID, token="t", tenant_id=TENANT_ID, role=role)

    app.dependency_overrides[get_current_user] = current_user


def _ids(response):
    return [row["job_id"] for row in response.json()["data"]]


def test_member_sees_only_own_jobs_in_own_tenant(client, db):
    db.job("mine", "d1", data={"no": "1"})
    db.job("colleague", "d2", user=OTHER_USER)
    db.job("foreign", "d3", tenant=OTHER_TENANT)
    db.job("other-template", "d4", revision="rev-9")

    body = client.get(URL).json()

    assert [row["job_id"] for row in body["data"]] == ["mine"]
    assert body["total"] == 1
    assert body["data"][0] == {
        "job_id": "mine", "document_id": "d1", "document_name": "d1.pdf", "status": "completed",
        "error": None, "created_at": "2026-01-01T00:00:00+00:00", "data": {"no": "1"},
    }


def test_admin_sees_the_tenant(client, db):
    db.job("mine", "d1", minute=1)
    db.job("colleague", "d2", user=OTHER_USER)
    db.job("foreign", "d3", tenant=OTHER_TENANT)
    _as("tenant_admin")

    assert _ids(client.get(URL)) == ["mine", "colleague"]


def test_newest_job_per_document_across_revisions(client, db):
    db.job("old", "d1", minute=1, data={"v": "old"})
    db.job("new", "d1", minute=2, revision="rev-2", status="failed", data={"v": "stale"})

    rows = client.get(URL).json()["data"]

    assert [(row["job_id"], row["status"], row["data"]) for row in rows] == [("new", "failed", None)]


def test_deleted_documents_are_dropped(client, db):
    db.job("kept", "d1")
    db.job("gone", "d2")
    db.tables["documents"] = [row for row in db.tables["documents"] if row["id"] != "d2"]

    assert _ids(client.get(URL)) == ["kept"]


def test_search_paging_and_active_cover_all_rows(client, db):
    for index, (name, status) in enumerate(
        [("Report A", "completed"), ("report B", "processing"), ("report C", "queued"), ("合同", "queued")]
    ):
        db.document(f"d{index}", name)
        db.job(f"j{index}", f"d{index}", minute=index, status=status)

    first = client.get(URL, params={"q": "REPORT", "limit": 2}).json()
    second = client.get(URL, params={"q": "REPORT", "limit": 2, "page": 2}).json()

    assert [row["job_id"] for row in first["data"]] == ["j2", "j1"]
    assert [row["job_id"] for row in second["data"]] == ["j0"]
    assert (first["total"], first["active"], second["active"]) == (3, 2, 2)
    assert client.get(URL).json()["active"] == 3


def test_reads_past_the_row_cap_with_bounded_in_filters(client, db):
    for index in range(1001):
        db.job(f"j{index:04d}", "d-many", minute=1)
    db.job("oldest", "d-old", minute=0)
    for index in range(150):
        db.job(f"k{index:03d}", f"doc{index:03d}", minute=2)

    body = client.get(URL, params={"limit": 100}).json()

    assert body["total"] == 152
    assert max(db.in_sizes) <= 100


def test_unknown_template_is_404(client, db):
    assert client.get("/api/tenants/me/templates/nope/results").status_code == 404


def test_limit_is_bounded(client, db):
    assert client.get(URL, params={"limit": 101}).status_code == 422
