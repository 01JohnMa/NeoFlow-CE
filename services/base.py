import asyncio
from functools import partial
from typing import Any, Callable, Optional


async def run_sync(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, partial(fn, *args, **kwargs))


class SupabaseClientMixin:
    """提供懒加载 Supabase 客户端的 Mixin，避免循环导入"""

    _client: Optional[object] = None

    def _get_client(self):
        if self._client is None:
            from services.supabase_service import supabase_service
            self._client = supabase_service.client
        return self._client

    async def _run_sync(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return await run_sync(fn, *args, **kwargs)
