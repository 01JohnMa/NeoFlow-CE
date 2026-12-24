"""控制台审核接口：结果、人工结论、访问控制和内置清单。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from services.document_review import ReviewError
from tests.conftest import DOCUMENT_ID, TENANT_ID, USER_ID
from tests.routes.test_jobs import user_client  # noqa: F401  (fixture)

JOB_ID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
RESULT = {"documents": [], "summary": {}, "checks": [
    {"name": "金额一致", "status": "pass", "severity": "high"}, {"name": "签字", "status": "pass", "severity": "low"}]}
JOB = {
    "job_id": JOB_ID, "tenant_id": TENANT_ID, "status": "completed", "document_ids": [DOCUMENT_ID],
    "usage": {"input_tokens": 10, "output_tokens": 2, "model_requests": 1},
    "execution_spec": {
        "capability": "review", "template": None,
        "effective_params": {"rules": {"checks": [{"name": "金额一致"}]}},
        "documents": [{"document_id": DOCUMENT_ID, "label": "订单"}],
    },
}
RESULT_URL = f"/api/jobs/{JOB_ID}/review-result"
DECISION_URL = f"/api/jobs/{JOB_ID}/review-decisions"


class _Table:
    """review_decisions / profiles 的内存替身，只支持这里用到的链式调用。"""

    def __init__(self, rows):
        self.rows, self.filters, self.action = rows, [], None

    def select(self, *_):
        return self

    def upsert(self, row, on_conflict):
        self.action = ("upsert", row, on_conflict.split(","))
        return self

    def delete(self):
        self.action = ("delete",)
        return self

    def eq(self, column, value):
        self.filters.append(lambda row: row[column] == value)
        return self

    def in_(self, column, values):
        self.filters.append(lambda row: row[column] in values)
        return self

    def execute(self):
        matched = [row for row in self.rows if all(check(row) for check in self.filters)]
        if self.action and self.action[0] == "upsert":
            _, new, keys = self.action
            self.rows[:] = [row for row in self.rows if any(row[key] != new[key] for key in keys)] + [new]
        elif self.action:
            self.rows[:] = [row for row in self.rows if row not in matched]
        return SimpleNamespace(data=matched)


@pytest.fixture
def stored(monkeypatch):
    """一份可改的存储：job、结果行、文档、结论表。"""
    from services import review_decisions
    from services.result_service import result_service

    state = SimpleNamespace(
        job=dict(JOB),
        rows=[{"job_id": JOB_ID, "data": RESULT, "engine": {}}],
        document={"id": DOCUMENT_ID, "user_id": USER_ID, "tenant_id": TENANT_ID, "original_file_name": "订单.pdf"},
        tables={"review_decisions": [], "profiles": [{"id": USER_ID, "display_name": "张三"}]},
    )
    monkeypatch.setattr("api.routes.reviews.get_job", AsyncMock(side_effect=lambda _: state.job))
    monkeypatch.setattr(result_service, "list_results", AsyncMock(side_effect=lambda **_: state.rows))
    monkeypatch.setattr("services.supabase_service.supabase_service.get_document",
                        AsyncMock(side_effect=lambda _: state.document))
    monkeypatch.setattr(review_decisions, "supabase_service", SimpleNamespace(
        client=SimpleNamespace(table=lambda name: _Table(state.tables[name]))))
    return state


def test_result_carries_rules_documents_and_decisions(user_client, stored):
    saved = user_client.put(f"{DECISION_URL}/1", json={"status": "not_applicable", "note": " 本次不涉及 "})
    assert saved.status_code == 200, saved.text
    decision = saved.json()["data"]
    assert (decision["status"], decision["note"], decision["decided_by_name"]) == ("not_applicable", "本次不涉及", "张三")

    data = user_client.get(RESULT_URL).json()["data"]
    assert data["result"] == RESULT
    assert data["rules"] == {"checks": [{"name": "金额一致"}]}
    assert data["template"] is None
    assert data["usage"]["total_tokens"] == 12
    assert data["documents"] == [{"document_id": DOCUMENT_ID, "display_name": "订单.pdf", "label": "订单"}]
    assert data["decisions"] == {"1": decision}


def test_compare_results_are_read_the_same_way(user_client, stored):
    url = f"/api/jobs/{JOB_ID}/compare-result"
    assert user_client.get(url).status_code == 404  # 是审核任务
    stored.job = {**JOB, "execution_spec": {**JOB["execution_spec"], "capability": "compare"}}
    stored.rows = [{"job_id": JOB_ID, "data": {"changes": []}, "engine": {}}]
    assert user_client.get(url).json()["data"] == {"job_id": JOB_ID, "result": {"changes": []}, "documents": [
        {"document_id": DOCUMENT_ID, "display_name": "订单.pdf", "label": "订单"}]}
    assert user_client.get(RESULT_URL).status_code == 404


def test_a_decision_can_be_changed_and_withdrawn(user_client, stored):
    user_client.put(f"{DECISION_URL}/0", json={"status": "pass"})
    user_client.put(f"{DECISION_URL}/0", json={"status": "fail", "note": ""})
    assert [(row["check_no"], row["status"], row["note"], row["tenant_id"], row["decided_by"])
            for row in stored.tables["review_decisions"]] == [(0, "fail", None, TENANT_ID, USER_ID)]
    assert user_client.delete(f"{DECISION_URL}/0").status_code == 200
    assert stored.tables["review_decisions"] == []


@pytest.mark.parametrize("body", [{}, {"status": "undetermined"}, {"status": "pass", "note": "x" * 2001}])
def test_decision_values_are_checked(user_client, stored, body):
    assert user_client.put(f"{DECISION_URL}/0", json=body).status_code == 422
    assert stored.tables["review_decisions"] == []


@pytest.mark.parametrize("check_no", ["2", "-1"])
def test_unknown_check_is_404(user_client, stored, check_no):
    assert user_client.put(f"{DECISION_URL}/{check_no}", json={"status": "pass"}).status_code == 404
    assert user_client.delete(f"{DECISION_URL}/{check_no}").status_code == 404


def test_a_job_without_a_result(user_client, stored):
    stored.job["status"] = "processing"
    assert user_client.get(RESULT_URL).status_code == 404
    assert user_client.put(f"{DECISION_URL}/0", json={"status": "pass"}).status_code == 409
    assert user_client.delete(f"{DECISION_URL}/0").status_code == 409


def test_other_capabilities_are_404(user_client, stored):
    stored.job["execution_spec"] = {"capability": "split"}
    assert user_client.get(RESULT_URL).status_code == 404
    assert user_client.put(f"{DECISION_URL}/0", json={"status": "pass"}).status_code == 404


@pytest.mark.parametrize("change", [
    {"user_id": "someone-else"},
    {"tenant_id": "ffffffff-ffff-4fff-8fff-ffffffffffff"},
])
def test_ordinary_members_only_reach_their_own_documents(user_client, stored, change):
    stored.document.update(change)
    assert user_client.get(RESULT_URL).status_code == 404
    assert user_client.put(f"{DECISION_URL}/0", json={"status": "pass"}).status_code == 404
    assert user_client.delete(f"{DECISION_URL}/0").status_code == 404
    assert stored.tables["review_decisions"] == []


def test_review_library_is_listed(user_client):
    entries = user_client.get("/api/review-library").json()["data"]
    assert entries and set(entries[0]) == {"id", "name", "description", "rules"}


def test_review_library_requires_login(unauth_client):
    assert unauth_client.get("/api/review-library").status_code == 401


def _annotated_url(document_id=DOCUMENT_ID):
    return f"/api/jobs/{JOB_ID}/review-annotated/{document_id}"


def _original(stored, tmp_path, name):
    path = tmp_path / name
    path.write_bytes(b"original")
    stored.job["document_ids"] = [DOCUMENT_ID]
    stored.document.update(file_path=str(path), original_file_name=name)


@pytest.mark.parametrize("suffix,media", [("pdf", "application/pdf"), ("docx", "wordprocessingml")])
def test_the_annotated_copy_is_downloaded_under_a_chinese_name(
        user_client, stored, monkeypatch, tmp_path, suffix, media):
    from services import review_annotation

    _original(stored, tmp_path, f"订单 A.{suffix}")
    calls = []
    monkeypatch.setattr(review_annotation, "annotate", lambda *args, **kwargs: calls.append((args, kwargs)) or b"done")
    user_client.put(f"{DECISION_URL}/1", json={"status": "fail"})

    response = user_client.get(_annotated_url())
    assert response.status_code == 200 and response.content == b"done"
    assert media in response.headers["content-type"]
    assert response.headers["content-disposition"] == (
        f"attachment; filename*=utf-8''%E8%AE%A2%E5%8D%95%20A-%E5%AE%A1%E6%A0%B8%E6%89%B9%E6%B3%A8.{suffix}")
    [(args, kwargs)] = calls
    assert args[1] == f".{suffix}" and kwargs["result"] == RESULT and kwargs["decisions"]["1"]["status"] == "fail"


def test_annotated_copy_refusals(user_client, stored, tmp_path):
    _original(stored, tmp_path, "扫描.png")
    response = user_client.get(_annotated_url())
    assert response.status_code == 409 and "只有 PDF 和 Word" in response.text

    _original(stored, tmp_path, "坏.pdf")
    response = user_client.get(_annotated_url())
    assert response.status_code == 409 and "重新" in response.text

    assert user_client.get(_annotated_url("someone-elses")).status_code == 404
    stored.document["file_path"] = str(tmp_path / "gone.pdf")
    assert user_client.get(_annotated_url()).status_code == 404
    stored.document["user_id"] = "someone-else"
    assert user_client.get(_annotated_url()).status_code == 404


@pytest.fixture
def drafting(monkeypatch, stored):
    """解析结果查询和起草引擎的替身。"""
    from services import review_drafting

    state = SimpleNamespace(parsed=[{"data": {"pages": []}}], rpc=[], seen=[],
                            outcome={"checks": [{"name": "一"}], "dropped": 0})

    def rpc(name, params):
        state.rpc.append((name, params))
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=state.parsed))

    async def draft_checks(*, document, invoke):
        state.seen.append(document)
        if isinstance(state.outcome, Exception):
            raise state.outcome
        return state.outcome

    monkeypatch.setattr("api.routes.reviews.supabase_service", SimpleNamespace(
        get_document=AsyncMock(side_effect=lambda _: stored.document), client=SimpleNamespace(rpc=rpc)))
    monkeypatch.setattr(review_drafting, "draft_checks", draft_checks)
    return state


def _draft(client):
    return client.post("/api/review-drafts", json={"document_id": DOCUMENT_ID})


def test_a_draft_is_made_from_the_latest_complete_parse(user_client, drafting):
    response = _draft(user_client)
    assert response.status_code == 200, response.text
    assert response.json() == {"success": True, "data": drafting.outcome}
    assert drafting.rpc == [("latest_complete_parse_result",
                             {"p_tenant_id": TENANT_ID, "p_document_id": DOCUMENT_ID})]
    assert (drafting.seen[0].document_id, drafting.seen[0].name) == (DOCUMENT_ID, "订单.pdf")


def test_draft_refusals(user_client, stored, drafting, monkeypatch):
    drafting.outcome = ReviewError("模型没有给出能用的结果")
    response = _draft(user_client)
    assert response.status_code == 502 and "模型没有给出能用的结果" in response.text
    drafting.outcome = httpx.ConnectError("http://internal-model:8000 boom")
    response = _draft(user_client)
    assert response.status_code == 502 and "internal-model" not in response.text

    drafting.parsed = []
    response = _draft(user_client)
    assert response.status_code == 409 and "先解析再起草" in response.text

    stored.document["user_id"] = "someone-else"
    assert _draft(user_client).status_code == 404

    monkeypatch.setattr("services.platform_model_client.model_access_mode", lambda: "relay")
    response = _draft(user_client)
    assert response.status_code == 503 and "平台模式不提供起草清单" in response.text


def test_drafting_requires_login(unauth_client):
    assert unauth_client.post("/api/review-drafts", json={"document_id": DOCUMENT_ID}).status_code == 401
