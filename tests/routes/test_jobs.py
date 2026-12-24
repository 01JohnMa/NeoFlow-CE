"""Job/Result 路由测试 — 创建、状态查询、结果读取、租户隔离。"""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from tests.conftest import DOCUMENT_ID, TENANT_ID, USER_ID

OTHER_TENANT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
CONFIG_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
REVISION_ID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
JOB_ID = "99999999-9999-4999-8999-999999999999"
RESULT_ID = "88888888-8888-4888-8888-888888888888"

REVISION = {"id": REVISION_ID, "configuration_id": CONFIG_ID, "revision_number": 1}
CONFIGURATION = {
    "id": CONFIG_ID,
    "tenant_id": TENANT_ID,
    "status": "published",
    "type": "parse",
}
JOB_DOCUMENT = {
    "id": DOCUMENT_ID,
    "tenant_id": TENANT_ID,
    "user_id": USER_ID,
}
JOB = {
    "job_id": JOB_ID,
    "tenant_id": TENANT_ID,
    "status": "queued",
    "created_by": USER_ID,
    "document_ids": [DOCUMENT_ID],
}
RESULT = {
    "id": RESULT_ID,
    "tenant_id": TENANT_ID,
    "job_id": JOB_ID,
    "document_id": DOCUMENT_ID,
    "sample_key": "parse",
    "data": {"sample_name": "LED灯"},
}


def _user(role: str, tenant_id=None):
    from api.dependencies.auth import CurrentUser

    return CurrentUser(
        user_id=USER_ID,
        token="test-token",
        tenant_id=tenant_id,
        role=role,
    )


def _make_client(role: str, tenant_id=TENANT_ID, monkeypatch=None):
    from api.main import app
    from api.dependencies.auth import get_current_user

    # 双通道鉴权（require_platform_or_user_scope）的用户通道回退不经 DI，
    # 需同时 patch auth 模块属性；dependency_overrides 覆盖仍用
    # Depends(get_current_user) 的旧路由。
    async def _user_channel_fallback(authorization=None):
        return _user(role, tenant_id)

    monkeypatch.setattr(
        "api.dependencies.auth.get_current_user", _user_channel_fallback
    )
    app.dependency_overrides[get_current_user] = lambda: _user(role, tenant_id)
    return TestClient(app)


@pytest.fixture
def user_client(monkeypatch):
    from api.main import app

    with _make_client("user", monkeypatch=monkeypatch) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def super_admin_client(monkeypatch):
    from api.main import app

    with _make_client("super_admin", tenant_id=None, monkeypatch=monkeypatch) as test_client:
        yield test_client
    app.dependency_overrides.clear()


class TestCreateJob:
    def test_unauthenticated_rejected(self, unauth_client):
        resp = unauth_client.post(
            "/api/jobs",
            json={"configuration_revision_id": REVISION_ID},
        )
        assert resp.status_code == 401

    def test_create_pins_revision_and_tenant(self, user_client):
        with patch("api.routes.jobs.configuration_service") as mock_svc, \
             patch("api.routes.jobs.supabase_service") as mock_supabase, \
             patch("api.routes.jobs.create_job", new_callable=AsyncMock, return_value=JOB_ID) as mock_create, \
             patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=JOB):
            mock_svc.get_revision = AsyncMock(return_value=REVISION)
            mock_svc.get_configuration = AsyncMock(return_value=CONFIGURATION)
            mock_supabase.get_document = AsyncMock(
                return_value={"id": DOCUMENT_ID, "tenant_id": TENANT_ID}
            )

            resp = user_client.post(
                "/api/jobs",
                json={"configuration_revision_id": REVISION_ID, "document_ids": [DOCUMENT_ID]},
            )

        assert resp.status_code == 201
        assert resp.json()["data"]["job_id"] == JOB_ID
        kwargs = mock_create.await_args.kwargs
        assert kwargs["tenant_id"] == TENANT_ID
        assert kwargs["configuration_revision_id"] == REVISION_ID
        assert kwargs["created_by"] == USER_ID
        assert kwargs["related_document_ids"] == [DOCUMENT_ID]

    def test_missing_revision_returns_404(self, user_client):
        with patch("api.routes.jobs.configuration_service") as mock_svc:
            mock_svc.get_revision = AsyncMock(return_value=None)
            resp = user_client.post(
                "/api/jobs",
                json={"configuration_revision_id": REVISION_ID},
            )
        assert resp.status_code == 404

    def test_cross_tenant_configuration_forbidden(self, user_client):
        with patch("api.routes.jobs.configuration_service") as mock_svc:
            mock_svc.get_revision = AsyncMock(return_value=REVISION)
            mock_svc.get_configuration = AsyncMock(
                return_value={**CONFIGURATION, "tenant_id": OTHER_TENANT_ID}
            )
            resp = user_client.post(
                "/api/jobs",
                json={"configuration_revision_id": REVISION_ID},
            )
        assert resp.status_code == 403

    def test_archived_configuration_conflict(self, user_client):
        with patch("api.routes.jobs.configuration_service") as mock_svc:
            mock_svc.get_revision = AsyncMock(return_value=REVISION)
            mock_svc.get_configuration = AsyncMock(
                return_value={**CONFIGURATION, "status": "archived"}
            )
            resp = user_client.post(
                "/api/jobs",
                json={"configuration_revision_id": REVISION_ID},
            )
        assert resp.status_code == 409

    @pytest.mark.parametrize("kind", ["classify", "split", "review"])
    def test_sorting_configuration_requires_dedicated_entry(self, user_client, kind):
        with patch("api.routes.jobs.configuration_service") as mock_svc, \
             patch("api.routes.jobs.create_job", new_callable=AsyncMock) as mock_create:
            mock_svc.get_revision = AsyncMock(return_value=REVISION)
            mock_svc.get_configuration = AsyncMock(return_value={**CONFIGURATION, "type": kind})
            resp = user_client.post("/api/jobs", json={"configuration_revision_id": REVISION_ID})
        assert resp.status_code == 409
        mock_create.assert_not_awaited()

    def test_revision_job_is_accepted(self, user_client):
        with patch("api.routes.jobs.configuration_service") as mock_svc, \
             patch("api.routes.jobs.supabase_service") as mock_supabase, \
             patch("api.routes.jobs.create_job", new_callable=AsyncMock, return_value=JOB_ID), \
             patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=JOB) as mock_get_job:
            mock_svc.get_revision = AsyncMock(return_value=REVISION)
            mock_svc.get_configuration = AsyncMock(return_value=CONFIGURATION)
            mock_supabase.get_document = AsyncMock(
                return_value={"id": DOCUMENT_ID, "tenant_id": TENANT_ID}
            )
            resp = user_client.post(
                "/api/jobs",
                json={"configuration_revision_id": REVISION_ID},
            )
        assert resp.status_code == 201
        assert resp.json()["data"]["job_id"] == JOB_ID
        mock_get_job.assert_awaited_once_with(JOB_ID)

    def test_extract_configuration_requires_dedicated_entry(self, user_client):
        with patch("api.routes.jobs.configuration_service") as mock_svc, \
             patch("api.routes.jobs.create_job", new_callable=AsyncMock) as mock_create:
            mock_svc.get_revision = AsyncMock(return_value=REVISION)
            mock_svc.get_configuration = AsyncMock(
                return_value={**CONFIGURATION, "type": "extract"}
            )
            resp = user_client.post(
                "/api/jobs",
                json={"configuration_revision_id": REVISION_ID, "document_ids": [DOCUMENT_ID]},
            )
        assert resp.status_code == 409
        assert "extract" in resp.json()["error"].lower()
        mock_create.assert_not_awaited()

    def test_document_from_other_tenant_returns_404(self, user_client):
        with patch("api.routes.jobs.configuration_service") as mock_svc, \
             patch("api.routes.jobs.supabase_service") as mock_supabase:
            mock_svc.get_revision = AsyncMock(return_value=REVISION)
            mock_svc.get_configuration = AsyncMock(return_value=CONFIGURATION)
            mock_supabase.get_document = AsyncMock(
                return_value={"id": DOCUMENT_ID, "tenant_id": OTHER_TENANT_ID}
            )
            resp = user_client.post(
                "/api/jobs",
                json={"configuration_revision_id": REVISION_ID, "document_ids": [DOCUMENT_ID]},
            )
        assert resp.status_code == 404




class TestGetJob:
    """控制台单个 Job 查询（详情页与能力页轮询）；不属于公开契约。"""

    def test_owner_can_read_job(self, user_client):
        with patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=JOB), \
             patch("services.public_v1_read_model.supabase_service") as mock_supabase:
            mock_supabase.get_document = AsyncMock(return_value={**JOB_DOCUMENT})
            resp = user_client.get(f"/api/jobs/{JOB_ID}")
        assert resp.status_code == 200
        assert resp.json()["job_id"] == JOB_ID
        assert resp.json()["status"] == "queued"

    def test_job_hidden_when_input_document_not_owned(self, user_client):
        with patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=JOB), \
             patch("services.public_v1_read_model.supabase_service") as mock_supabase:
            mock_supabase.get_document = AsyncMock(return_value={
                **JOB_DOCUMENT, "user_id": "22222222-2222-4222-8222-222222222222",
            })
            resp = user_client.get(f"/api/jobs/{JOB_ID}")
        assert resp.status_code == 404

    def test_other_tenant_job_hidden(self, user_client):
        job = {**JOB, "tenant_id": OTHER_TENANT_ID}
        with patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=job):
            resp = user_client.get(f"/api/jobs/{JOB_ID}")
        assert resp.status_code == 404

    def test_legacy_job_without_tenant_hidden_from_stranger(self, user_client):
        job = {**JOB, "tenant_id": None, "created_by": "someone-else", "document_ids": []}
        with patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=job):
            resp = user_client.get(f"/api/jobs/{JOB_ID}")
        assert resp.status_code == 404

    def test_super_admin_can_read_any_job(self, super_admin_client):
        job = {**JOB, "tenant_id": OTHER_TENANT_ID}
        with patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=job):
            resp = super_admin_client.get(f"/api/jobs/{JOB_ID}")
        assert resp.status_code == 200

    def test_missing_job_returns_404(self, user_client):
        with patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=None):
            resp = user_client.get(f"/api/jobs/{JOB_ID}")
        assert resp.status_code == 404

    def test_not_in_public_openapi(self):
        from api.main import app

        assert "/api/jobs/{job_id}" not in app.openapi()["paths"]


class TestGetParseResult:
    PARSE_DATA = {
        "pages": [{"page_no": 1, "width": 100, "height": 200, "blocks": []}],
        "markdown": "# Demo",
        "engine": {"name": "mineru", "backend": "pipeline"},
        "warnings": [],
    }

    def test_returns_parse_result_for_job(self, user_client):
        row = {**RESULT, "sample_key": "parse", "data": self.PARSE_DATA}
        with patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=JOB), \
             patch("api.routes.jobs.supabase_service") as mock_supabase, \
             patch("services.public_v1_read_model.supabase_service", mock_supabase), \
             patch("api.routes.jobs.result_service") as mock_results:
            mock_supabase.get_document = AsyncMock(return_value={**JOB_DOCUMENT})
            mock_results.list_results = AsyncMock(return_value=[row])
            resp = user_client.get(f"/api/jobs/{JOB_ID}/parse-result")

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["result_id"] == RESULT_ID
        assert body["data"] == self.PARSE_DATA
        assert mock_results.list_results.await_args.kwargs["job_id"] == JOB_ID
        assert mock_results.list_results.await_args.kwargs["sample_key"] == "parse"

    def test_returns_404_without_parse_result(self, user_client):
        with patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=JOB), \
             patch("api.routes.jobs.supabase_service") as mock_supabase, \
             patch("services.public_v1_read_model.supabase_service", mock_supabase), \
             patch("api.routes.jobs.result_service") as mock_results:
            mock_supabase.get_document = AsyncMock(return_value={**JOB_DOCUMENT})
            mock_results.list_results = AsyncMock(return_value=[])
            mock_results.get_document_parse_result = AsyncMock(return_value=None)
            resp = user_client.get(f"/api/jobs/{JOB_ID}/parse-result")

        assert resp.status_code == 404

    def test_does_not_fall_back_to_document_parse_result(self, user_client):
        """Job ParseResult 必须归属于当前 Job，不能读取文档最新结果。"""
        row = {**RESULT, "job_id": None, "sample_key": "parse", "data": self.PARSE_DATA}
        with patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=JOB), \
             patch("api.routes.jobs.supabase_service") as mock_supabase, \
             patch("services.public_v1_read_model.supabase_service", mock_supabase), \
             patch("api.routes.jobs.result_service") as mock_results:
            mock_supabase.get_document = AsyncMock(return_value={**JOB_DOCUMENT})
            mock_results.list_results = AsyncMock(return_value=[])
            mock_results.get_document_parse_result = AsyncMock(return_value=row)
            resp = user_client.get(f"/api/jobs/{JOB_ID}/parse-result")

        assert resp.status_code == 404
        mock_results.get_document_parse_result.assert_not_awaited()

    def test_cross_tenant_job_hidden(self, user_client):
        job = {**JOB, "tenant_id": OTHER_TENANT_ID}
        with patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=job), \
             patch("api.routes.jobs.result_service") as mock_results:
            resp = user_client.get(f"/api/jobs/{JOB_ID}/parse-result")

        assert resp.status_code == 404
        mock_results.list_results.assert_not_called()


class TestGetParseText:
    PARSE_DATA = {
        "pages": [
            {
                "page_no": page_no,
                "markdown": "",
                "blocks": [
                    {"id": f"p{page_no}-b1", "type": "text", "text": f"第{page_no}页正文",
                     "bbox": [0, 0, 1, 1], "reading_order": 1},
                    {"id": f"p{page_no}-b2", "type": "footer", "text": "页脚",
                     "bbox": [0, 0, 1, 1], "reading_order": 2},
                ],
            }
            for page_no in (1, 2, 3)
        ],
        "markdown": "# Demo",
    }

    def _get(self, client, path, rows):
        with patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=JOB), \
             patch("api.routes.jobs.supabase_service") as mock_supabase, \
             patch("services.public_v1_read_model.supabase_service", mock_supabase), \
             patch("api.routes.jobs.result_service") as mock_results:
            mock_supabase.get_document = AsyncMock(return_value={**JOB_DOCUMENT})
            mock_results.list_results = AsyncMock(return_value=rows)
            return client.get(path)

    def test_returns_selected_pages_as_text(self, user_client):
        row = {**RESULT, "data": self.PARSE_DATA}
        resp = self._get(user_client, f"/api/jobs/{JOB_ID}/parse-result/text?pages=1,3", [row])

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["page_count"] == 3
        assert data["pages"] == [
            {"page_no": 1, "text": "[p1-b1] 第1页正文"},
            {"page_no": 3, "text": "[p3-b1] 第3页正文"},
        ]

    def test_without_pages_returns_all_pages(self, user_client):
        row = {**RESULT, "data": self.PARSE_DATA}
        resp = self._get(user_client, f"/api/jobs/{JOB_ID}/parse-result/text", [row])

        assert [page["page_no"] for page in resp.json()["data"]["pages"]] == [1, 2, 3]

    def test_invalid_pages_rejected(self, user_client):
        resp = self._get(user_client, f"/api/jobs/{JOB_ID}/parse-result/text?pages=3-1", [])

        assert resp.status_code == 422

    def test_cross_tenant_job_hidden(self, user_client):
        job = {**JOB, "tenant_id": OTHER_TENANT_ID}
        with patch("api.routes.jobs.get_job", new_callable=AsyncMock, return_value=job), \
             patch("api.routes.jobs.result_service") as mock_results:
            resp = user_client.get(f"/api/jobs/{JOB_ID}/parse-result/text")

        assert resp.status_code == 404
        mock_results.list_results.assert_not_called()


class TestListJobs:
    def test_lists_jobs_for_current_tenant(self, user_client):
        with patch(
            "api.routes.jobs.list_jobs",
            new_callable=AsyncMock,
            return_value=([JOB], 1),
        ) as mock_list:
            resp = user_client.get("/api/jobs")

        assert resp.status_code == 200
        assert resp.json()["data"] == [JOB]
        assert mock_list.await_args.kwargs["tenant_id"] == TENANT_ID
        assert mock_list.await_args.kwargs["limit"] == 50

    def test_user_without_tenant_gets_empty_list(self):
        from api.main import app
        from api.dependencies.auth import get_current_user

        app.dependency_overrides[get_current_user] = lambda: _user("user", None)
        try:
            with TestClient(app) as client, patch(
                "api.routes.jobs.list_jobs",
                new_callable=AsyncMock,
                return_value=([], 0),
            ) as mock_list:
                resp = client.get("/api/jobs")
        finally:
            app.dependency_overrides.clear()

        assert resp.status_code == 200
        assert resp.json()["data"] == []
        mock_list.assert_not_awaited()

    def test_super_admin_not_scoped_to_tenant(self, super_admin_client):
        with patch(
            "api.routes.jobs.list_jobs",
            new_callable=AsyncMock,
            return_value=([JOB], 1),
        ) as mock_list:
            resp = super_admin_client.get("/api/jobs")

        assert resp.status_code == 200
        assert mock_list.await_args.kwargs["tenant_id"] is None

    def test_capability_extract_collects_revision_ids(self, user_client):
        with patch(
            "api.routes.jobs.list_jobs",
            new_callable=AsyncMock,
            return_value=([JOB], 1),
        ) as mock_list, patch(
            "api.routes.jobs.configuration_service"
        ) as mock_svc:
            mock_svc.list_configurations = AsyncMock(
                return_value=[{"id": "cfg-1"}, {"id": "cfg-2"}]
            )
            mock_svc.list_revision_ids = AsyncMock(return_value=["rev-1", "rev-2"])

            resp = user_client.get("/api/jobs?capability=extract")

        assert resp.status_code == 200
        assert mock_list.await_args.kwargs["capability"] == "extract"
        assert mock_list.await_args.kwargs["capability_revision_ids"] == ["rev-1", "rev-2"]
        mock_svc.list_revision_ids.assert_awaited_once_with(["cfg-1", "cfg-2"])

    def test_capability_extract_db_error_not_disguised_as_empty(self, user_client):
        with patch(
            "api.routes.jobs.list_jobs",
            new_callable=AsyncMock,
            return_value=([], 0),
        ), patch(
            "api.routes.jobs.configuration_service"
        ) as mock_svc:
            mock_svc.list_configurations = AsyncMock(side_effect=RuntimeError("db down"))

            with pytest.raises(RuntimeError):
                user_client.get("/api/jobs?capability=extract")


# ---- 分类 / 拆分：控制台结果与按段存成文档 ----

SEGMENTS = [
    {"category": "发票", "start_page": 1, "end_page": 1, "confidence": "high"},
    {"category": "合同/协议", "start_page": 2, "end_page": 3, "confidence": "medium"},
    {"category": None, "start_page": 4, "end_page": 4, "confidence": "low"},
]


def _sorting_job(capability="split", status="completed"):
    return {
        **JOB, "status": status, "usage": {"input_tokens": 10, "output_tokens": 2, "model_requests": 1},
        "execution_spec": {
            "capability": capability,
            "effective_params": {"rules": {"categories": [{"name": "发票", "description": None}]}},
            "template": None,
        },
    }


def _sorting_stubs(monkeypatch, job, *, data=None):
    from services.result_service import result_service

    rows = [] if data is None else [{"job_id": JOB_ID, "data": data, "engine": {}}]
    monkeypatch.setattr("api.routes.jobs.get_job", AsyncMock(return_value=job))
    monkeypatch.setattr("api.routes.jobs.can_access_job", AsyncMock(return_value=True))
    monkeypatch.setattr(result_service, "list_results", AsyncMock(return_value=rows))


class TestSortingResult:
    URL = f"/api/jobs/{JOB_ID}/sorting-result"

    def test_returns_result_rules_and_usage(self, user_client, monkeypatch):
        data = {"page_count": 4, "segments": SEGMENTS, "omitted_pages": []}
        _sorting_stubs(monkeypatch, _sorting_job(), data=data)
        monkeypatch.setattr(
            "api.routes.jobs.supabase_service.get_document", AsyncMock(return_value={"file_path": "/uploads/a.PDF"}))

        body = user_client.get(self.URL).json()["data"]

        assert body["capability"] == "split"
        assert body["document_id"] == DOCUMENT_ID
        assert body["result"] == data
        assert body["savable"] is True
        assert body["rules"] == {"categories": [{"name": "发票", "description": None}]}
        assert body["template"] is None
        assert body["usage"] == {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12, "model_requests": 1}

    def test_other_capability_or_missing_result_is_404(self, user_client, monkeypatch):
        _sorting_stubs(monkeypatch, {**JOB, "execution_spec": {"capability": "extract"}}, data={})
        assert user_client.get(self.URL).status_code == 404
        _sorting_stubs(monkeypatch, _sorting_job())
        assert user_client.get(self.URL).status_code == 404

    def test_invisible_job_is_404(self, user_client, monkeypatch):
        _sorting_stubs(monkeypatch, _sorting_job(), data={})
        monkeypatch.setattr("api.routes.jobs.can_access_job", AsyncMock(return_value=False))
        assert user_client.get(self.URL).status_code == 404


class TestSplitDocuments:
    URL = f"/api/jobs/{JOB_ID}/split-documents"

    def _setup(self, monkeypatch, tmp_path, *, job=None, suffix=".pdf"):
        from pypdf import PdfWriter

        from config.settings import settings
        from services.supabase_service import supabase_service

        source = tmp_path / f"source{suffix}"
        writer = PdfWriter()
        for number in range(1, 5):
            writer.add_blank_page(width=100 + number, height=200)
        with source.open("wb") as handle:
            writer.write(handle)
        _sorting_stubs(monkeypatch, job or _sorting_job(), data={"segments": SEGMENTS})
        monkeypatch.setattr(settings, "UPLOAD_FOLDER", str(tmp_path / "uploads"))
        monkeypatch.setattr(supabase_service, "get_document", AsyncMock(return_value={
            **JOB_DOCUMENT, "file_path": str(source), "original_file_name": "一摞材料.pdf",
        }))
        create, delete = AsyncMock(), AsyncMock()
        monkeypatch.setattr(supabase_service, "create_document", create)
        monkeypatch.setattr(supabase_service, "delete_document", delete)
        return create, delete

    def test_cuts_every_segment_into_its_own_document(self, user_client, monkeypatch, tmp_path):
        from pypdf import PdfReader

        create, _ = self._setup(monkeypatch, tmp_path)

        response = user_client.post(self.URL, json={"segments": None})

        assert response.status_code == 201, response.text
        documents = response.json()["data"]["documents"]
        assert [d["segment"] for d in documents] == [0, 1, 2]
        assert [d["display_name"] for d in documents] == [
            "一摞材料-发票-1页.pdf", "一摞材料-合同_协议-2-3页.pdf", "一摞材料-未归类-4页.pdf",
        ]
        rows = [call.args[0] for call in create.await_args_list]
        assert [row["id"] for row in rows] == [d["document_id"] for d in documents]
        assert all(row["user_id"] == USER_ID and row["tenant_id"] == TENANT_ID and row["content_hash"] for row in rows)
        widths = [[int(page.mediabox.width) for page in PdfReader(row["file_path"]).pages] for row in rows]
        assert widths == [[101], [102, 103], [104]]

    def test_picks_selected_segments(self, user_client, monkeypatch, tmp_path):
        self._setup(monkeypatch, tmp_path)
        documents = user_client.post(self.URL, json={"segments": [2]}).json()["data"]["documents"]
        assert [d["segment"] for d in documents] == [2]

    @pytest.mark.parametrize("segments", [[], [3], [-1], [0, 0], [True], ["0"]])
    def test_invalid_indexes_are_422(self, user_client, monkeypatch, tmp_path, segments):
        create, _ = self._setup(monkeypatch, tmp_path)
        assert user_client.post(self.URL, json={"segments": segments}).status_code == 422
        create.assert_not_awaited()

    def test_non_pdf_original_is_409(self, user_client, monkeypatch, tmp_path):
        self._setup(monkeypatch, tmp_path, suffix=".docx")
        response = user_client.post(self.URL, json={})
        assert response.status_code == 409
        assert response.json()["error"] == "只有 PDF 能按页存成单独的文件"

    def test_unfinished_and_non_split_jobs_are_refused(self, user_client, monkeypatch, tmp_path):
        self._setup(monkeypatch, tmp_path, job=_sorting_job(status="processing"))
        assert user_client.post(self.URL, json={}).status_code == 409
        self._setup(monkeypatch, tmp_path, job=_sorting_job("classify"))
        assert user_client.post(self.URL, json={}).status_code == 404

    def test_failure_removes_documents_created_by_this_call(self, user_client, monkeypatch, tmp_path):
        create, delete = self._setup(monkeypatch, tmp_path)
        create.side_effect = [None, RuntimeError("db down")]

        response = user_client.post(self.URL, json={})

        assert response.status_code >= 500
        delete.assert_awaited_once_with(create.await_args_list[0].args[0]["id"])
        assert list((tmp_path / "uploads").iterdir()) == []

    def test_console_routes_stay_out_of_openapi(self):
        from api.main import app

        paths = app.openapi()["paths"]
        assert "/api/jobs/{job_id}/sorting-result" not in paths
        assert "/api/jobs/{job_id}/split-documents" not in paths
