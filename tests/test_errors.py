"""Error classification, retry policy, and base-URL handling."""

from __future__ import annotations

import httpx2
import pytest
from fake_clipbox import FakeClipBox

from met_share import (
    Forbidden,
    InvalidRequest,
    MetShare,
    MetShareError,
    NetworkError,
    NotFound,
    RateLimited,
    ServerError,
    TooLarge,
    Unauthorized,
    UnexpectedResponse,
    UploadIncomplete,
    UploadSessionExpired,
)
from met_share._errors import exception_for_status

pytestmark = pytest.mark.anyio

FAKE_BASE = "https://fake.invalid"


# --- status mapping ---------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, InvalidRequest),
        (401, Unauthorized),
        (403, Forbidden),
        (404, NotFound),
        (409, UploadIncomplete),
        (410, UploadSessionExpired),
        (413, TooLarge),
        (429, RateLimited),
        (500, ServerError),
        (502, ServerError),
        (503, ServerError),
        (501, MetShareError),
        (418, MetShareError),
    ],
)
def test_status_codes_map_to_typed_exceptions(status: int, expected: type) -> None:
    error = exception_for_status(status, "whatever the server said")
    assert isinstance(error, expected), f"{status} produced {type(error).__name__}"
    assert error.status == status


def test_error_text_is_preserved_but_not_used_for_classification() -> None:
    """Case differences in the server's text must not change the class."""
    lower = exception_for_status(400, "invalid upload")
    upper = exception_for_status(400, "Invalid upload metadata")
    assert type(lower) is type(upper) is InvalidRequest


# --- retry behaviour --------------------------------------------------------


async def test_server_error_is_retried_then_succeeds() -> None:
    server = FakeClipBox()
    server.fail_next(500, method="GET", path="/api/clip/", times=2)
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("retry me", count=1)
        meta = await ms.info(clip.code)
    assert meta.code == clip.code
    assert server.count_requests("GET", "/api/clip/") == 3


async def test_server_error_is_raised_after_retries_are_exhausted() -> None:
    server = FakeClipBox()
    server.fail_next(500, method="GET", path="/api/clip/", times=10)
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0, retries=2) as ms:
        with pytest.raises(ServerError):
            await ms.info("10000")
    assert server.count_requests("GET", "/api/clip/") == 3  # initial + 2 retries


async def test_client_error_is_not_retried() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(NotFound):
            await ms.info("99999")
    assert server.count_requests("GET", "/api/clip/") == 1


async def test_rate_limit_is_retried() -> None:
    server = FakeClipBox()
    server.fail_next(429, method="GET", path="/api/clip/", times=1)
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("x", count=1)
        meta = await ms.info(clip.code)
    assert meta.code == clip.code


async def test_connection_failure_is_wrapped_as_network_error() -> None:
    server = FakeClipBox()
    server.drop_next_connections(times=5)
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0, retries=1) as ms:
        with pytest.raises(NetworkError):
            await ms.info("10000")


async def test_transient_connection_failure_recovers() -> None:
    server = FakeClipBox()
    server.drop_next_connections(times=1)
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("survives", count=1)
        meta = await ms.info(clip.code)
    assert meta.code == clip.code


# --- unexpected payloads ----------------------------------------------------


async def test_unexpected_payload_raises_typed_error() -> None:
    server = FakeClipBox()

    def garbage(request):
        return httpx2.Response(200, json={"nonsense": True})

    server._info = lambda path: garbage(None)  # type: ignore[assignment,method-assign]
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(UnexpectedResponse):
            await ms.info("12345")


async def test_non_json_success_body_raises() -> None:
    server = FakeClipBox()

    def html(request):
        return httpx2.Response(200, text="<html>front end</html>")

    server._dispatch = lambda request: html(request)  # type: ignore[assignment,method-assign]
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(MetShareError):
            await ms.discover()


# --- base URL ---------------------------------------------------------------


def test_default_base_points_at_the_public_instance() -> None:
    from met_share import DEFAULT_BASE

    assert DEFAULT_BASE == "https://box.d.mett.top:444"
    client = MetShare()
    assert client.base_url.startswith("https://box.d.mett.top:444")


@pytest.mark.parametrize("bad", ["", "not-a-url", "/relative/only"])
def test_invalid_base_url_is_rejected(bad: str) -> None:
    with pytest.raises(ValueError):
        MetShare(bad)


async def test_custom_base_is_used_for_requests_and_returned_urls() -> None:
    server = FakeClipBox()
    other = "https://elsewhere.example:8443"
    async with MetShare(other, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(b"data", filename="c.bin")
        meta = await ms.info(clip.code)
        resolved = await ms.receive(clip.code)

    assert clip.pickup_url.startswith(f"{other}/api/clip/")
    assert clip.download_url.startswith(f"{other}/api/file/")
    assert meta.code == clip.code
    from met_share import ReceivedFile

    assert isinstance(resolved, ReceivedFile)
    assert resolved.download_url.startswith(f"{other}/api/file/")


async def test_server_returned_relative_url_is_made_absolute() -> None:
    """The server emits site-root-relative paths; the SDK must resolve them."""
    server = FakeClipBox(relative_urls=True)
    async with MetShare(
        "https://deep.example:9443", transport=server.transport, retry_backoff=0.0
    ) as ms:
        clip = await ms.send_file(b"relative", filename="rel.bin")
    assert clip.download_url.startswith("https://deep.example:9443/api/file/")
    assert "/api/file/" in clip.download_url


async def test_base_with_path_prefix_still_resolves_absolute_urls_correctly() -> None:
    """SDK requests honour the prefix; server URLs are rooted at the site root.

    The server generates ``/api/file/...`` against its own root, so prefixing it
    again with the proxy path would 404. This test pins that distinction.
    """
    base = "https://proxy.example/prefix"
    server = FakeClipBox(path_prefix="/prefix")
    async with MetShare(base, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(b"prefix data", filename="p.bin")
        built = ms._client.build_request("GET", "api/config").url
        payload = await ms.read(clip.code)

    assert str(built) == "https://proxy.example/prefix/api/config"
    # Server-returned URLs are anchored at the origin, not the prefixed path.
    assert clip.download_url.startswith("https://proxy.example/api/file/")
    assert "/prefix/api/file/" not in clip.download_url
    assert payload == b"prefix data"


async def test_absolute_url_from_server_is_left_intact() -> None:
    """Some deployments emit absolute URLs; the SDK must not mangle them."""
    server = FakeClipBox(relative_urls=False, public_origin="https://fake.invalid")
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(b"absolute url", filename="abs.bin")
        assert clip.download_url.startswith("https://fake.invalid/api/file/")
        assert await ms.read(clip.code) == b"absolute url"


async def test_probe_and_discover() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        assert await ms.probe() is True
        config = await ms.discover()
    assert config.upload_direct_first is True
    assert config.site_url == "https://fake.invalid"


async def test_probe_returns_false_on_failure() -> None:
    class Dead(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise httpx2.ConnectError("down", request=request)

    async with MetShare(FAKE_BASE, transport=Dead(), retry_backoff=0.0, retries=0) as ms:
        assert await ms.probe() is False
