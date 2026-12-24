"""file_url 下载：主机白名单、不跟随重定向、大小与总时长上限。"""

import asyncio
import ipaddress

import httpx
import pytest
from fastapi import HTTPException

from api.exceptions import FileSizeError
from config.settings import settings
from services import remote_file

_PDF = b"%PDF-1.4 sniffable"


def _serve(monkeypatch, handler):
    async def resolve(host, port):
        return ["8.8.8.8"]

    monkeypatch.setattr(remote_file, "_resolve_host_ips", resolve)
    monkeypatch.setattr(
        remote_file,
        "_client",
        lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=False
        ),
    )


@pytest.mark.asyncio
async def test_downloads_allowlisted_file_as_upload(monkeypatch):
    monkeypatch.setattr(settings, "FILE_URL_ALLOWED_HOSTS", "files.example, other.example")
    _serve(monkeypatch, lambda request: httpx.Response(200, content=_PDF))

    upload = await remote_file.fetch_remote_upload(
        "https://FILES.example/bucket/%E6%96%B9%E6%A1%88.pdf?X-Signature=abc"
    )

    assert upload.filename == "方案.pdf"
    assert await upload.read() == _PDF


@pytest.mark.asyncio
async def test_wildcard_still_rejects_private_host(monkeypatch):
    monkeypatch.setattr(settings, "FILE_URL_ALLOWED_HOSTS", "*")
    _serve(monkeypatch, lambda request: pytest.fail("must not download"))
    monkeypatch.setattr(
        remote_file,
        "_resolve_host_ips",
        lambda host, port: _resolved(["10.0.0.8"]),
    )

    with pytest.raises(HTTPException) as exc:
        await remote_file.fetch_remote_upload("http://10.0.0.8:9000/docs/a.pdf")
    assert exc.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.8", "172.16.0.1", "192.168.1.1", "169.254.1.1", "100.100.100.200", "::1"],
)
async def test_rejects_non_global_dns_addresses(monkeypatch, address):
    monkeypatch.setattr(settings, "FILE_URL_ALLOWED_HOSTS", "*")
    _serve(monkeypatch, lambda request: pytest.fail("must not download"))
    monkeypatch.setattr(
        remote_file,
        "_resolve_host_ips",
        lambda host, port: _resolved([address]),
    )

    with pytest.raises(HTTPException) as exc:
        await remote_file.fetch_remote_upload("https://files.example/a.pdf")
    assert exc.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allowed", "url"),
    [
        ("", "https://files.example/a.pdf"),
        ("files.example", "https://evil.example/a.pdf"),
        ("files.example", "file:///etc/passwd"),
        ("files.example", "https://user:pw@files.example/a.pdf"),
        ("*", "file:///etc/passwd"),
        ("*", "https://user:pw@files.example/a.pdf"),
    ],
)
async def test_rejects_without_downloading(monkeypatch, allowed, url):
    monkeypatch.setattr(settings, "FILE_URL_ALLOWED_HOSTS", allowed)
    _serve(monkeypatch, lambda request: pytest.fail("must not download"))

    with pytest.raises(HTTPException) as exc:
        await remote_file.fetch_remote_upload(url)
    assert exc.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", ["files.example", "*"])
async def test_redirect_is_not_followed(monkeypatch, allowed):
    monkeypatch.setattr(settings, "FILE_URL_ALLOWED_HOSTS", allowed)
    _serve(
        monkeypatch,
        lambda request: httpx.Response(302, headers={"location": "http://127.0.0.1/secret"}),
    )

    with pytest.raises(HTTPException) as exc:
        await remote_file.fetch_remote_upload("https://files.example/a.pdf")
    assert exc.value.status_code == 422
    assert exc.value.detail == "file_url 下载失败"


@pytest.mark.asyncio
async def test_oversized_download_is_rejected(monkeypatch):
    monkeypatch.setattr(settings, "FILE_URL_ALLOWED_HOSTS", "files.example")
    monkeypatch.setattr(settings, "MAX_FILE_SIZE", 8)
    _serve(monkeypatch, lambda request: httpx.Response(200, content=_PDF))

    with pytest.raises(FileSizeError):
        await remote_file.fetch_remote_upload("https://files.example/a.pdf")


@pytest.mark.asyncio
async def test_slow_download_is_cut_off_by_total_timeout(monkeypatch):
    monkeypatch.setattr(settings, "FILE_URL_ALLOWED_HOSTS", "*")
    monkeypatch.setattr(remote_file, "_TIMEOUT_SECONDS", 0.05)

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, content=_PDF)

    _serve(monkeypatch, slow)

    with pytest.raises(HTTPException) as exc:
        await remote_file.fetch_remote_upload("https://files.example/a.pdf")
    assert exc.value.status_code == 422
    assert exc.value.detail == "file_url 下载超时"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "content", "expected"),
    [
        ("https://files.example/files/123/download?sign=abc", _PDF, "download.pdf"),
        ("https://files.example/", _PDF, "download.pdf"),
        ("https://files.example/export.php", b"\x89PNG\r\n\x1a\nrest", "export.php.png"),
        ("https://files.example/files/123/download", b"plain text", "download.txt"),
        ("https://files.example/a.pdf", b"\x89PNG\r\n\x1a\nrest", "a.pdf"),
    ],
)
async def test_extension_comes_from_content_only_when_path_has_none(
    monkeypatch, url, content, expected
):
    """下载链接路径没有可识别扩展名时按内容补扩展名；路径已有扩展名则原样交给入库校验。"""
    monkeypatch.setattr(settings, "FILE_URL_ALLOWED_HOSTS", "files.example")
    _serve(monkeypatch, lambda request: httpx.Response(200, content=content))

    upload = await remote_file.fetch_remote_upload(url)

    assert upload.filename == expected
    assert await upload.read() == content


async def _resolved(addresses):
    return addresses


@pytest.mark.asyncio
async def test_pinned_backend_connects_to_validated_ip(monkeypatch):
    targets = []

    class Backend:
        async def connect_tcp(self, *args):
            targets.append(args)
            return object()

        async def connect_unix_socket(self, *args):
            return object()

        async def sleep(self, seconds):
            return None

    monkeypatch.setattr(remote_file, "AutoBackend", lambda: Backend())
    backend = remote_file._PinnedNetworkBackend("files.example", ["203.0.113.7"])

    await backend.connect_tcp("files.example", 443)

    assert targets[0][0] == "203.0.113.7"


@pytest.mark.asyncio
async def test_dns_resolution_does_not_block_other_tasks(monkeypatch):
    monkeypatch.setattr(settings, "FILE_URL_ALLOWED_HOSTS", "files.example")
    _serve(monkeypatch, lambda request: httpx.Response(200, content=_PDF))
    resolved = asyncio.Event()

    async def resolve(host, port):
        await asyncio.sleep(0.02)
        resolved.set()
        return ["8.8.8.8"]

    monkeypatch.setattr(remote_file, "_resolve_host_ips", resolve)
    task = asyncio.create_task(remote_file.fetch_remote_upload("https://files.example/a.pdf"))
    await asyncio.wait_for(resolved.wait(), timeout=0.2)
    await task
    assert resolved.is_set()
