"""Parse/Extract 的 file_url 入参：按引用下载调用方文件（供 Agent/MCP 等无法上传字节的调用方）。

只允许下载 ``FILE_URL_ALLOWED_HOSTS`` 列出的主机，留空即关闭，``*`` 不限主机（域名
未定前的过渡配置）；不跟随重定向（重定向可能离开白名单主机），大小沿用单文件上限。
下载结果作为一个普通上传文件进入既有的文件校验与入库流程，后续行为与 ``files`` 上传
完全一致。
"""

from __future__ import annotations

import asyncio
import io
import ipaddress
import os
import socket
from contextlib import aclosing
from urllib.parse import unquote, urlsplit

import httpcore
import httpx
from fastapi import HTTPException
from starlette.datastructures import UploadFile
from httpcore._backends.auto import AutoBackend

from api.exceptions import FileSizeError
from config.settings import settings
from services.document_ingestion import allowed_extensions, sniff_physical_format

# 整个下载的总时限：AI Center 网关等应用响应最多 30 秒，下载必须留出提交任务的余量，
# 否则网关已超时而任务仍被创建，调用方拿不到 job_id
_TIMEOUT_SECONDS = 15.0


def _allowed_hosts() -> frozenset[str]:
    return frozenset(
        host.strip().lower()
        for host in settings.FILE_URL_ALLOWED_HOSTS.split(",")
        if host.strip()
    )


def _client(*, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
        transport=transport,
    )


async def _resolve_host_ips(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    resolved = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses: list[str] = []
    for result in resolved:
        address = str(ipaddress.ip_address(result[4][0]))
        if address not in addresses:
            addresses.append(address)
    return addresses


class _PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Connect to the already-validated address while retaining the URL host."""

    def __init__(self, host: str, addresses: list[str]):
        self._host = host
        self._addresses = addresses
        self._next_address = 0
        self._backend = AutoBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        if host != self._host:
            raise OSError("file_url host changed during connection")
        address = self._addresses[self._next_address % len(self._addresses)]
        self._next_address += 1
        return await self._backend.connect_tcp(
            address, port, timeout, local_address, socket_options
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._backend.connect_unix_socket(path, timeout, socket_options)

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class _HTTPXResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream):
        self._stream = stream

    async def __aiter__(self):
        async for chunk in self._stream:
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


class _PinnedAsyncHTTPTransport(httpx.AsyncBaseTransport):
    def __init__(self, host: str, addresses: list[str]):
        self._pool = httpcore.AsyncConnectionPool(
            network_backend=_PinnedNetworkBackend(host, addresses)
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        core_request = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        response = await self._pool.handle_async_request(core_request)
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_HTTPXResponseStream(response.stream),
            extensions=response.extensions,
            request=request,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def _is_public_ip(value: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    value = ipaddress.ip_address(value)
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    return value.is_global and value not in cgnat


async def fetch_remote_upload(url: str) -> UploadFile:
    allowed = _allowed_hosts()
    if not allowed:
        raise HTTPException(status_code=422, detail="file_url 未开启")
    target = url.strip()
    parts = urlsplit(target)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host or parts.username or parts.password:
        raise HTTPException(status_code=422, detail="file_url 必须是不含账号信息的 http(s) 地址")
    if "*" not in allowed and host not in allowed:
        raise HTTPException(status_code=422, detail="file_url 主机不在允许列表")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
        addresses = await _resolve_host_ips(host, port)
    except (OSError, ValueError):
        raise HTTPException(status_code=422, detail="file_url 目标地址无法解析")
    if not addresses or any(not _is_public_ip(address) for address in addresses):
        raise HTTPException(status_code=422, detail="file_url 目标地址不允许")
    filename = os.path.basename(unquote(parts.path))

    data = bytearray()
    try:
        transport = _PinnedAsyncHTTPTransport(host, [str(address) for address in addresses])
        async with asyncio.timeout(_TIMEOUT_SECONDS), _client(transport=transport) as client:
            async with client.stream("GET", target) as response:
                if response.status_code != 200:
                    raise HTTPException(
                        status_code=422,
                        detail="file_url 下载失败",
                    )
                async with aclosing(response.aiter_bytes()) as chunks:
                    async for chunk in chunks:
                        data.extend(chunk)
                        if len(data) > settings.MAX_FILE_SIZE:
                            raise FileSizeError(
                                settings.MAX_FILE_SIZE / 1024 / 1024,
                                scope=f"文件 {filename or host}",
                            )
    except TimeoutError as exc:
        raise HTTPException(
            status_code=422, detail="file_url 下载超时"
        ) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=422, detail="file_url 下载失败"
        ) from exc
    if os.path.splitext(filename)[1].lower() not in allowed_extensions():
        # 下载链接常不带扩展名：按内容判定格式补上；判定不了就原样交给入库校验拒绝
        sniffed = sniff_physical_format(bytes(data))
        if sniffed is not None:
            filename = (filename or "download") + sniffed.extensions[0]
    return UploadFile(file=io.BytesIO(bytes(data)), filename=filename, headers={})
