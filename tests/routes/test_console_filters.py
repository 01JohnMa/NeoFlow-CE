"""控制台的服务端筛选（文档、任务）与原件单页图片。

用真实的 postgrest 查询构造器、只拦截发请求的一步，断言发给 PostgREST 的参数本身。
"""

import io
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote_plus

import pytest
from fastapi.testclient import TestClient
from postgrest import SyncPostgrestClient

from api.dependencies.auth import CurrentUser, get_current_user
from api.main import app

TENANT_ID = "11111111-1111-4111-8111-111111111111"
USER_ID = "22222222-2222-4222-8222-222222222222"
DOC_ID = "33333333-3333-4333-8333-333333333333"


def _user(role="user", tenant_id=TENANT_ID):
    return CurrentUser(user_id=USER_ID, email="u@example.com", role=role, tenant_id=tenant_id, token="t")


@pytest.fixture
def client():
    app.dependency_overrides[get_current_user] = lambda: _user()
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _list_documents(client, params=None, rows=None, total=0):
    """返回 (响应, [列表请求参数, 计数请求参数])。"""
    sent = []

    async def run(fn):
        builder = getattr(fn, "__self__", None)
        if builder is None:  # 列表请求是 lambda：query.order(...).range(...).execute()
            captured = {}

            def fake_execute(self):
                captured["params"] = self.params
                return SimpleNamespace(data=[dict(row) for row in rows or []], count=None)

            with patch("postgrest._sync.request_builder.SyncQueryRequestBuilder.execute", fake_execute):
                result = fn()
            sent.append(captured["params"])
            return result
        sent.append(builder.params)
        return SimpleNamespace(data=[], count=total)

    real = SyncPostgrestClient("http://postgrest.invalid")
    with patch("api.routes.documents.query._run_supabase", side_effect=run), \
         patch("api.routes.documents.query.supabase_service", SimpleNamespace(client=real)), \
         patch("api.routes.documents.query._attach_document_activity", new_callable=AsyncMock):
        response = client.get("/api/documents/", params=params or {})
    return response, [list(params.multi_items()) for params in sent]


def _get(params, key):
    return [value for name, value in params if name == key]


class TestDocumentFilters:
    def test_no_filters_keeps_permission_scope_only(self, client):
        response, (items, count) = _list_documents(client)

        assert response.status_code == 200
        for params in (items, count):
            assert _get(params, "user_id") == [f"eq.{USER_ID}"]
            assert not _get(params, "or")
        assert _get(items, "select") == ["*"]
        assert _get(count, "select") == ["id"]

    def test_filters_apply_to_list_and_count(self, client):
        response, (items, count) = _list_documents(
            client,
            {
                "q": "报告",
                "created_from": "2026-01-01T00:00:00+08:00",
                "created_to": "2026-02-01T00:00:00+08:00",
                "activity": "extracted",
            },
            total=7,
        )

        assert response.json()["total"] == 7
        for params in (items, count):
            assert _get(params, "user_id") == [f"eq.{USER_ID}"]
            assert _get(params, "or") == [
                '(display_name.imatch."报告",original_file_name.imatch."报告",file_name.imatch."报告")'
            ]
            assert _get(params, "created_at") == [
                "gte.2026-01-01T00:00:00+08:00",
                "lt.2026-02-01T00:00:00+08:00",
            ]
            assert _get(params, "results.sample_key") == ["eq.extract"]
            assert _get(params, "results") == []
        assert _get(items, "select") == ["*,results!inner(id)"]
        assert _get(count, "select") == ["id,results!inner(id)"]

    def test_unparsed_is_a_left_embed_that_must_be_empty(self, client):
        _, (items, count) = _list_documents(client, {"activity": "unparsed"})

        for params in (items, count):
            assert _get(params, "results.sample_key") == ["eq.parse"]
            assert _get(params, "results") == ["is.null"]
        assert _get(items, "select") == ["*,results!left(id)"]

    def test_embedded_rows_do_not_leak_into_items(self, client):
        response, _ = _list_documents(
            client, {"activity": "parsed"}, rows=[{"id": DOC_ID, "results": [{"id": "r1"}]}]
        )

        assert response.json()["items"] == [{"id": DOC_ID}]

    @pytest.mark.parametrize(
        "text",
        ["100%", "a_b", "a\\b", "a,b", "(1)", 'say "hi"', "a*b", "x.y?[z]{2}|^$+", '"),id.not.is.null,("'],
    )
    def test_search_text_stays_literal(self, client, text):
        _, (items, _) = _list_documents(client, {"q": text})
        (condition,) = _get(items, "or")

        # 按 PostgREST 的引号规则拆开：必须正好是三个条件，值里的内容出不了引号。
        quoted = r'"(?:\\.|[^"\\])*"'
        parts = re.fullmatch(
            rf"\(display_name\.imatch\.({quoted}),original_file_name\.imatch\.({quoted}),"
            rf"file_name\.imatch\.({quoted})\)",
            condition,
            re.S,
        )
        assert parts
        pattern = re.sub(r"\\(.)", r"\1", parts.group(1)[1:-1])
        # 正则按字面匹配原文，而不是把 % _ * 当通配符。
        assert re.fullmatch(pattern, text)
        assert not re.search(pattern, "completely different")

    @pytest.mark.parametrize(
        "params",
        [
            {"created_from": "yesterday"},
            {"created_to": "2026-13-01T00:00:00Z"},
            {"activity": "done"},
            {"page": 0},
            {"limit": 0},
            {"limit": 101},
        ],
    )
    def test_invalid_params_rejected(self, client, params):
        response, sent = _list_documents(client, params)

        assert response.status_code == 422
        assert sent == []


class TestJobFilters:
    def _list(self, client, query=""):
        sent = []

        def fake_execute(self):
            sent.append(unquote_plus(str(self.params)))
            return SimpleNamespace(data=[], count=42)

        real = SyncPostgrestClient("http://postgrest.invalid")
        with patch("services.jobs.ledger.supabase_service", SimpleNamespace(client=real)), \
             patch("postgrest._sync.request_builder.SyncQueryRequestBuilder.execute", fake_execute):
            response = client.get(f"/api/jobs{query}")
        return response, sent

    def test_filters_and_total(self, client):
        response, (rows, count) = self._list(
            client, "?status=failed&created_from=2026-01-01T00:00:00Z&offset=50&limit=25"
        )

        assert response.json() == {"success": True, "data": [], "total": 42}
        for sent in (rows, count):
            assert f"tenant_id=eq.{TENANT_ID}" in sent
            assert f"created_by=eq.{USER_ID}" in sent
            assert "status=eq.failed" in sent
            assert "created_at=gte.2026-01-01T00:00:00+00:00" in sent
        assert "offset=50" in rows and "limit=25" in rows
        assert "offset" not in count

    @pytest.mark.parametrize("query", ["?status=done", "?offset=-1", "?created_from=abc"])
    def test_invalid_params_rejected(self, client, query):
        response, sent = self._list(client, query)

        assert response.status_code == 422
        assert sent == []

    def test_no_tenant_has_total_zero(self):
        app.dependency_overrides[get_current_user] = lambda: _user(tenant_id=None)
        try:
            response = TestClient(app).get("/api/jobs")
        finally:
            app.dependency_overrides.clear()

        assert response.json() == {"success": True, "data": [], "total": 0}


class TestDocumentPageImage:
    def _get(self, client, document, page=1, query=""):
        async def run(fn):
            return SimpleNamespace(data=[document] if document else [])

        with patch("api.routes.documents.query._run_supabase", side_effect=run):
            return client.get(f"/api/documents/{DOC_ID}/pages/{page}/image{query}")

    def _document(self, path, user_id=USER_ID):
        return {"id": DOC_ID, "user_id": user_id, "tenant_id": TENANT_ID, "file_path": str(path)}

    def test_renders_png(self, client, tmp_path):
        from PIL import Image

        source = tmp_path / "scan.png"
        Image.new("RGB", (40, 30), "white").save(source)

        response = self._get(client, self._document(source))

        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.headers["cache-control"] == "private, max-age=300"
        assert response.headers["x-page-count"] == "1"
        assert Image.open(io.BytesIO(response.content)).size == (40, 30)

    @pytest.mark.parametrize("suffix", [".png", ".pdf"])
    def test_width_downscales_and_default_is_unchanged(self, client, tmp_path, suffix):
        from PIL import Image

        from services.grounding_render import render_highlighted_page

        source = tmp_path / f"page{suffix}"
        Image.new("RGB", (600, 800), "white").save(source)
        document = self._document(source)
        full = self._get(client, document)

        small = self._get(client, document, query="?width=240")

        assert full.content == render_highlighted_page(str(source), 1, [])
        assert Image.open(io.BytesIO(small.content)).size == (240, 320)
        # 不放大：比原尺寸宽时与默认输出一样。
        assert self._get(client, document, query="?width=1600").content == full.content
        for bad in ("63", "1601", "abc"):
            assert self._get(client, document, query=f"?width={bad}").status_code == 422

    def test_error_mapping(self, client, tmp_path):
        word = tmp_path / "a.docx"
        word.write_bytes(b"x")
        image = tmp_path / "a.png"
        image.write_bytes(b"x")

        assert self._get(client, self._document(word)).status_code == 409
        assert self._get(client, self._document(image), page=2).status_code == 404
        assert self._get(client, self._document(tmp_path / "gone.pdf")).status_code == 404
        assert self._get(client, self._document(image), page=0).status_code == 422
        assert self._get(client, None).status_code == 404

    def test_other_users_document_hidden(self, client, tmp_path):
        other = self._document(tmp_path / "a.pdf", user_id="44444444-4444-4444-8444-444444444444")

        assert self._get(client, other).status_code == 404

    def test_requires_login(self):
        assert TestClient(app).get(f"/api/documents/{DOC_ID}/pages/1/image").status_code == 401

    def test_not_in_public_openapi(self):
        assert "/api/documents/{document_id}/pages/{page_no}/image" not in app.openapi()["paths"]
