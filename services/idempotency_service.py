"""持久化的提交幂等记录。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from loguru import logger

from services.base import SupabaseClientMixin


RETENTION = timedelta(hours=24)


class IdempotencyService(SupabaseClientMixin):
    _instance: Optional["IdempotencyService"] = None
    _client = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    @property
    def _table(self):
        return self._get_client().table("idempotency_records")

    async def _purge_expired(self) -> None:
        cutoff = (datetime.now(timezone.utc) - RETENTION).isoformat()
        await self._run_sync(
            lambda: self._table.delete().lt("created_at", cutoff).execute()
        )

    async def claim(
        self,
        *,
        owner: str,
        operation: str,
        key: str,
        fingerprint: str,
    ) -> Dict[str, Any]:
        """预留幂等键，返回 ``new``、``reused`` 或 ``in_use``。"""
        await self._purge_expired()
        query = (
            self._table.select("owner,operation,idempotency_key,fingerprint,resource_id,created_at")
            .eq("owner", owner)
            .eq("operation", operation)
            .eq("idempotency_key", key)
            .limit(1)
        )
        result = await self._run_sync(query.execute)
        existing = (result.data or [None])[0]
        if existing:
            if existing.get("fingerprint") != fingerprint:
                return {"status": "reused", "resource_id": None, "different": True}
            if not existing.get("resource_id"):
                return {"status": "in_use", "resource_id": None, "different": False}
            return {"status": "reused", "resource_id": str(existing["resource_id"]), "different": False}

        try:
            await self._run_sync(
                lambda: self._table.insert(
                    {
                        "owner": owner,
                        "operation": operation,
                        "idempotency_key": key,
                        "fingerprint": fingerprint,
                        "resource_id": None,
                    }
                ).execute()
            )
        except Exception:
            # A concurrent insert is the expected race. Read the winner's row so
            # same-content requests can replay it and unfinished requests get 409.
            winner = await self._run_sync(
                lambda: self._table.select("fingerprint,resource_id")
                .eq("owner", owner)
                .eq("operation", operation)
                .eq("idempotency_key", key)
                .limit(1)
                .execute()
            )
            row = (winner.data or [None])[0]
            if row and row.get("fingerprint") == fingerprint:
                if row.get("resource_id"):
                    return {"status": "reused", "resource_id": str(row["resource_id"]), "different": False}
                return {"status": "in_use", "resource_id": None, "different": False}
            if row:
                return {"status": "reused", "resource_id": None, "different": True}
            logger.exception("幂等键写入失败")
            raise
        return {"status": "new", "resource_id": None, "different": False}

    async def complete(
        self, *, owner: str, operation: str, key: str, resource_id: str
    ) -> None:
        await self._run_sync(
            lambda: self._table.update({"resource_id": resource_id})
            .eq("owner", owner)
            .eq("operation", operation)
            .eq("idempotency_key", key)
            .execute()
        )

    async def release(self, *, owner: str, operation: str, key: str) -> None:
        await self._run_sync(
            lambda: self._table.delete()
            .eq("owner", owner)
            .eq("operation", operation)
            .eq("idempotency_key", key)
            .is_("resource_id", "null")
            .execute()
        )


idempotency_service = IdempotencyService()
