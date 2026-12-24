from typing import Optional, Dict, Any
from loguru import logger

from services.base import SupabaseClientMixin


class TenantService(SupabaseClientMixin):

    _instance: Optional['TenantService'] = None
    _client = None
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance
    
    async def get_user_profile(self, user_id: str) -> Optional[Dict[str, Any]]:
        """
        获取用户的 profile 信息（包含租户和角色）
        """
        try:
            result = await self._run_sync(
                lambda: self._get_client()
                .table("profiles")
                .select("*, tenants(id, name, code)")
                .eq("id", user_id)
                .execute()
            )
            if not result.data:
                return None

            return result.data[0]
        except Exception as e:
            logger.error(f"获取用户 profile 失败: {e}")
            return None
    
    async def update_user_profile(
        self, 
        user_id: str, 
        tenant_id: Optional[str] = None,
        role: Optional[str] = None,
        display_name: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """
        更新用户 profile
        """
        try:
            data = {}
            if tenant_id is not None:
                data["tenant_id"] = tenant_id
            if role is not None:
                data["role"] = role
            if display_name is not None:
                data["display_name"] = display_name
            
            if not data:
                return await self.get_user_profile(user_id)
            
            result = await self._run_sync(
                lambda: self._get_client().table("profiles").update(data).eq("id", user_id).execute()
            )
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error(f"更新用户 profile 失败: {e}")
            raise
    
tenant_service = TenantService()
