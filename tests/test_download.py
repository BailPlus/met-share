"""Download behaviour: streaming, atomic writes, and access metering."""

from __future__ import annotations

import io
import os

import httpx2
import pytest
from fake_clipbox import FakeClipBox

from met_share import FileClip, MetShare, MetShareError, NotFound

pytestmark = pytest.mark.anyio

FAKE_BASE = "https://fake.invalid"


async def test_read_returns_exact_bytes() -> None:
    server = FakeClipBox()
    payload = os.urandom(5000)
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(payload, filename="r.bin")
        got = await ms.read(clip.code)
    assert got == payload


async def test_download_consumes_exactly_one_access() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(b"payload", filename="m.bin", count=5)
        before = (await ms.info(clip.code)).remaining_count
        await ms.read(clip.code)
        after = (await ms.info(clip.code)).remaining_count
    assert before - after == 1


async def test_save_to_path_is_atomic(tmp_path) -> None:
    server = FakeClipBox()
    payload = os.urandom(3000)
    dest = tmp_path / "out.bin"
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(payload, filename="s.bin")
        result = await ms.save(clip.code, dest)
    assert dest.read_bytes() == payload
    assert result.size == len(payload)
    assert result.path == str(dest)
    assert result.filename == "s.bin"
    assert not (tmp_path / "out.bin.part").exists()


async def test_save_refuses_to_overwrite_by_default(tmp_path) -> None:
    server = FakeClipBox()
    dest = tmp_path / "exists.bin"
    dest.write_bytes(b"old")
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(b"new", filename="e.bin")
        with pytest.raises(FileExistsError):
            await ms.save(clip.code, dest)
    assert dest.read_bytes() == b"old"


async def test_save_with_overwrite_replaces(tmp_path) -> None:
    server = FakeClipBox()
    dest = tmp_path / "exists.bin"
    dest.write_bytes(b"old")
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(b"new", filename="e.bin")
        await ms.save(clip.code, dest, overwrite=True)
    assert dest.read_bytes() == b"new"


async def test_save_to_file_object_reports_no_path() -> None:
    server = FakeClipBox()
    payload = b"into a buffer"
    sink = io.BytesIO()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(payload, filename="b.bin")
        result = await ms.save(clip.code, sink)
    assert sink.getvalue() == payload
    assert result.path is None
    assert result.size == len(payload)


async def test_save_accepts_uploaded_clip_object(tmp_path) -> None:
    server = FakeClipBox()
    payload = b"via clip object"
    dest = tmp_path / "o.bin"
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(payload, filename="o.bin")
        assert isinstance(clip, FileClip)
        await ms.save(clip, dest)
    assert dest.read_bytes() == payload


async def test_stream_yields_chunks_and_metadata() -> None:
    server = FakeClipBox()
    payload = os.urandom(200_000)
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(payload, filename="st.bin")
        collected = bytearray()
        async with ms.stream(clip.code) as handle:
            assert handle.filename == "st.bin"
            assert handle.size == len(payload)
            assert handle.content_type
            async for chunk in handle:
                collected.extend(chunk)
    assert bytes(collected) == payload


async def test_stream_produces_multiple_chunks_for_large_payload() -> None:
    server = FakeClipBox()
    payload = os.urandom(300_000)
    sizes: list[int] = []
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(payload, filename="mc.bin")
        async with ms.stream(clip) as handle:
            async for chunk in handle:
                sizes.append(len(chunk))
    assert len(sizes) > 1
    assert sum(sizes) == len(payload)


async def test_stream_closes_connection_when_body_is_not_read() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(b"x" * 1000, filename="nr.bin", count=3)
        async with ms.stream(clip.code) as handle:
            assert handle.size == 1000
            # Deliberately never iterate.
        meta = await ms.info(clip.code)
    # The access was spent by the GET, not by reading the body.
    assert meta.remaining_count == 2


async def test_download_progress_reports_bytes() -> None:
    server = FakeClipBox()
    payload = os.urandom(150_000)
    seen: list[int] = []
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(payload, filename="p.bin")
        await ms.read(clip.code)  # warm-up sanity, consumes one
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        await ms.save(
            clip.code,
            io.BytesIO(),
            progress=lambda p: seen.append(p.bytes_done),
        )
    assert seen[-1] == len(payload)
    assert all(isinstance(value, int) for value in seen)


async def test_download_of_deleted_code_raises_not_found() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(NotFound):
            await ms.read("99999")


async def test_partial_file_is_cleaned_up_when_transfer_breaks(
    tmp_path, server: FakeClipBox
) -> None:
    """A transfer that dies mid-body must leave no ``.part`` and no dest file."""
    payload = os.urandom(8192)
    dest = tmp_path / "will-fail.bin"

    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(payload, filename="w.bin", count=5)

    class ExplodingStream(httpx2.AsyncByteStream):
        """Emits one block, then fails — simulating a dropped connection."""

        async def __aiter__(self):
            yield payload[:4096]
            raise httpx2.ReadError("injected mid-stream failure")

    original_download = server._download

    def broken_download(request):
        response = original_download(request)
        if response.status_code == 200:
            return httpx2.Response(
                200,
                stream=ExplodingStream(),
                headers=dict(response.headers),
            )
        return response

    server._download = broken_download  # type: ignore[method-assign]

    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(MetShareError):
            await ms.save(clip.code, dest)

    assert not dest.exists(), "destination must never appear half-written"
    assert not (tmp_path / "will-fail.bin.part").exists(), "partial file must be removed"


async def test_range_is_not_offered_on_the_public_api(tmp_path) -> None:
    """Guards the deliberate omission: no resume, because each range costs."""
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(b"abc", filename="x.bin")
        with pytest.raises(TypeError):
            # Deliberately illegal: proves no range/resume kwarg exists.
            await ms.save(clip.code, tmp_path / "x.bin", range="bytes=0-1")  # ty: ignore[unknown-argument]
