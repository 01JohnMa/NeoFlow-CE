"""SupabaseService 单元测试 — 异常日志稳定性、异步卸载。"""

import pytest
from unittest.mock import MagicMock, AsyncMock, patch, PropertyMock
from datetime import datetime

from loguru import logger

from services.supabase_service import SupabaseService


@pytest.fixture
def svc():
    instance = SupabaseService()
    instance._client = MagicMock()
    return instance


class TestLoggingSafety:
    """异常日志稳定性"""

    @pytest.mark.asyncio
    async def test_create_document_logs_exception_with_braces_without_secondary_error(self, svc):
        """创建文档失败时，异常消息含大括号也不会触发日志二次报错"""
        svc._client.table.side_effect = Exception(
            "{'code': 'PGRST204', 'message': \"Column push_attachment does not exist\"}"
        )

        with patch.object(logger, "error") as mock_logger_error:
            with pytest.raises(Exception, match="PGRST204"):
                await svc.create_document({"id": "doc-001", "push_attachment": True})

        mock_logger_error.assert_called_once()


class TestAsyncOffloading:
    @pytest.mark.asyncio
    async def test_get_document_uses_run_sync_for_blocking_execute(self, svc):
        chain = MagicMock()
        chain.select.return_value = chain
        chain.eq.return_value = chain
        chain.execute.return_value = MagicMock(data=[{"id": "doc-1"}])
        svc._client.table.return_value = chain

        with patch.object(svc, "_run_sync", new_callable=AsyncMock) as mock_run_sync:
            mock_run_sync.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)
            result = await svc.get_document("doc-1")

        assert result == {"id": "doc-1"}
        mock_run_sync.assert_awaited_once()


class TestInFlightDuplicateGuard:
    """直连抽取在途去重（ADR-0013）：只看抽取任务，解析、分类、拆分在途不拦抽取。"""

    @staticmethod
    def _chain(svc, rows):
        chain = MagicMock()
        for method in ("select", "eq", "in_", "or_"):
            getattr(chain, method).return_value = chain
        chain.execute.return_value = MagicMock(data=rows)
        svc._client.table.return_value = chain
        return chain

    @pytest.mark.asyncio
    async def test_only_extract_jobs_are_queried(self, svc):
        chain = self._chain(svc, [])

        assert await svc.has_in_flight_job_for_documents("tenant-1", ["doc-1"]) is False

        chain.in_.assert_called_once_with("status", ["queued", "processing"])
        chain.or_.assert_called_once_with(
            "execution_spec.is.null,execution_spec->>capability.eq.extract"
        )

    @pytest.mark.asyncio
    async def test_matching_extract_job_blocks(self, svc):
        self._chain(svc, [{"document_ids": ["doc-0", "doc-1"]}])

        assert await svc.has_in_flight_job_for_documents("tenant-1", ["doc-1"]) is True
