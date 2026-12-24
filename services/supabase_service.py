from datetime import datetime
from typing import Optional, Dict, Any, List

from loguru import logger
from postgrest import SyncPostgrestClient

from config.settings import settings
from services.base import SupabaseClientMixin


class SupabaseService(SupabaseClientMixin):

    _instance: Optional['SupabaseService'] = None
    _client: Optional[SyncPostgrestClient] = None
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance
    
    def _build_rest_client(
        self,
        api_key: str,
        authorization: Optional[str] = None,
    ) -> SyncPostgrestClient:
        return SyncPostgrestClient(
            settings.SUPABASE_URL,
            headers={
                "apikey": api_key,
                "Authorization": authorization or f"Bearer {api_key}",
            },
        )

    async def initialize(self):
        try:
            self._client = self._build_rest_client(settings.SUPABASE_SERVICE_ROLE_KEY)
            logger.info(f"✓ PostgREST 客户端已创建: {settings.SUPABASE_URL}")
            return True
        except Exception as e:
            logger.error(f"✗ PostgREST 客户端创建失败: {e}")
            raise
    
    @property
    def client(self) -> SyncPostgrestClient:
        if not self._client:
            raise RuntimeError("Supabase未初始化，请先调用initialize()")
        return self._client
    
    async def create_document(self, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            result = await self._run_sync(
                lambda: self.client.table("documents").insert(data).execute()
            )
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error("创建文档失败: {}", e)
            raise
    
    async def get_document(self, document_id: str) -> Optional[Dict[str, Any]]:
        try:
            result = await self._run_sync(
                lambda: self.client.table("documents").select("*").eq("id", document_id).execute()
            )
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error(f"获取文档失败: {e}")
            raise
    
    async def update_document(self, document_id: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            result = await self._run_sync(
                lambda: self.client.table("documents").update(data).eq("id", document_id).execute()
            )
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error(f"更新文档失败: {e}")
            raise
    
    async def delete_document(self, document_id: str) -> bool:
        try:
            await self._run_sync(
                lambda: self.client.table("documents").delete().eq("id", document_id).execute()
            )
            return True
        except Exception as e:
            logger.error(f"删除文档失败: {e}")
            return False

    async def list_document_ids_by_content_hash(self, tenant_id: str, content_hash: str) -> List[str]:
        """按租户 + 内容哈希查历史文档 id（直连 Extract 在途去重，ADR-0013）。"""
        try:
            result = await self._run_sync(
                lambda: self.client.table("documents")
                .select("id")
                .eq("tenant_id", tenant_id)
                .eq("content_hash", content_hash)
                .execute()
            )
            return [row["id"] for row in result.data or []]
        except Exception as e:
            logger.error(f"按内容哈希查询文档失败: {e}")
            raise

    async def has_in_flight_job_for_documents(self, tenant_id: str, document_ids: List[str]) -> bool:
        if not document_ids:
            return False
        try:
            result = await self._run_sync(
                lambda: self.client.table("processing_jobs")
                .select("document_ids")
                .eq("tenant_id", tenant_id)
                .in_("status", ["queued", "processing"])
                # 只看抽取任务：解析（含 read_document）、分类、拆分在途不算重复抽取
                .or_("execution_spec.is.null,execution_spec->>capability.eq.extract")
                .execute()
            )
            wanted = set(document_ids)
            for row in result.data or []:
                if wanted.intersection(row.get("document_ids") or []):
                    return True
            return False
        except Exception as e:
            logger.error(f"查询在途任务失败: {e}")
            raise

    @staticmethod
    def _rpc_first_row(result) -> Dict[str, Any]:
        """PostgREST 对 RETURNS TABLE 可能回 list 或 dict，两种都取第一行；没有行时回空字典。"""
        data = result.data
        row = data if isinstance(data, dict) else ((data or [None])[0])
        return dict(row or {})

    async def admit_extract_request(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """调用 admit_extract_request（迁移 060），返回 {status, job_id, document_id, reason}。

        文档权限、幂等键、同内容在途冲突、活动 Job 上限与 Job 入库在数据库的同一个事务里完成；
        受理失败（含响应丢失）直接抛出，由调用方决定怎么处理已上传的文档。
        """
        result = await self._run_sync(
            lambda: self.client.rpc("admit_extract_request", params).execute()
        )
        row = self._rpc_first_row(result)
        return {
            "status": row.get("out_status"),
            "job_id": row.get("out_job_id"),
            "document_id": row.get("out_document_id"),
            "reason": row.get("out_reason"),
        }

    async def delete_document_guarded(
        self, *, document_id: str, requester_id: str, is_admin: bool
    ) -> Dict[str, Any]:
        """调用 delete_document_guarded（迁移 024），返回 {status, file_path, reason}。

        租户锁内校验权限与活动占用后删除文档行；status 为 ok 时行已删除，file_path 供调用方删文件。
        文档被未终态的 Job 引用时回 conflict，什么都不删。
        """
        result = await self._run_sync(
            lambda: self.client.rpc(
                "delete_document_guarded",
                {
                    "p_document_id": document_id,
                    "p_requester_id": requester_id,
                    "p_is_admin": is_admin,
                },
            ).execute()
        )
        row = self._rpc_first_row(result)
        return {
            "status": row.get("out_status"),
            "file_path": row.get("out_file_path"),
            "reason": row.get("out_reason"),
        }

    async def get_job_metrics(self) -> Dict[str, Any]:
        try:
            pending_result = await self._run_sync(
                lambda: self.client.table("processing_jobs").select("job_id", count="exact").in_("status", ["queued", "pending", "processing"]).execute()
            )
            failed_result = await self._run_sync(
                lambda: self.client.table("processing_jobs").select("job_id", count="exact").eq("status", "failed").execute()
            )
            completed_result = await self._run_sync(
                lambda: self.client.table("processing_jobs").select("job_id", count="exact").eq("status", "completed").execute()
            )
            recent_queue_result = await self._run_sync(
                lambda: self.client.table("processing_jobs").select("created_at,updated_at,status").order("created_at", desc=True).limit(20).execute()
            )

            queue_durations = []
            for row in recent_queue_result.data or []:
                if row.get("status") in ("processing", "completed", "failed") and row.get("created_at") and row.get("updated_at"):
                    try:
                        created_at = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
                        updated_at = datetime.fromisoformat(str(row["updated_at"]).replace("Z", "+00:00"))
                        queue_durations.append(max(0, int((updated_at - created_at).total_seconds())))
                    except ValueError:
                        continue

            avg_queue_seconds = int(sum(queue_durations) / len(queue_durations)) if queue_durations else 0
            active_jobs = pending_result.count or 0
            failed_jobs = failed_result.count or 0
            completed_jobs = completed_result.count or 0

            escalation_reasons: list[str] = []
            recommended_action = "stay_on_current_architecture"
            if avg_queue_seconds >= 300:
                escalation_reasons.append("任务平均排队时长已超过 5 分钟")
            if active_jobs > max(4, settings.DOC_PROCESS_MAX_CONCURRENCY * 2):
                escalation_reasons.append("当前活跃任务数持续高于 API 进程可舒适承载范围")
            if failed_jobs > completed_jobs and failed_jobs > 0:
                escalation_reasons.append("失败任务数量已超过完成任务数量")

            if len(escalation_reasons) >= 2:
                recommended_action = "consider_half_worker"
            if avg_queue_seconds >= 600 and active_jobs > max(6, settings.DOC_PROCESS_MAX_CONCURRENCY * 3):
                recommended_action = "consider_full_worker"

            return {
                "active_jobs": active_jobs,
                "failed_jobs": failed_jobs,
                "completed_jobs": completed_jobs,
                "avg_queue_seconds": avg_queue_seconds,
                "sample_size": len(queue_durations),
                "recommended_action": recommended_action,
                "escalation_reasons": escalation_reasons,
                "observed_at": datetime.now().isoformat(),
            }
        except Exception as e:
            logger.error(f"获取任务指标失败: {e}")
            return {
                "active_jobs": 0,
                "failed_jobs": 0,
                "completed_jobs": 0,
                "avg_queue_seconds": 0,
                "sample_size": 0,
                "recommended_action": "stay_on_current_architecture",
                "escalation_reasons": [],
                "observed_at": datetime.now().isoformat(),
            }
    
supabase_service = SupabaseService()



