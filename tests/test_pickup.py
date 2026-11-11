"""Pickup semantics: type detection and access accounting."""

from __future__ import annotations

import pytest
from fake_clipbox import FakeClipBox

from met_share import (
    ClipMeta,
    MetShare,
    NotAFile,
    NotFound,
    ReceivedFile,
    ReceivedLink,
    ReceivedText,
)

pytestmark = pytest.mark.anyio

FAKE_BASE = "https://fake.invalid"


async def test_info_never_consumes_an_access() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("payload", count=2)
        before = (await ms.info(clip.code)).remaining_count
        for _ in range(5):
            await ms.info(clip.code)
        after = (await ms.info(clip.code)).remaining_count
    assert before == after == 2


async def test_info_reports_kind_for_each_clip_type() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        file_clip = await ms.send_file(b"file bytes", filename="f.bin")
        text_clip = await ms.send_text("some text")
        link_clip = await ms.send_text("https://example.com/page", link=True)

        file_meta = await ms.info(file_clip.code)
        text_meta = await ms.info(text_clip.code)
        link_meta = await ms.info(link_clip.code)

    assert file_meta.kind == "file"
    assert file_meta.filename == "f.bin"
    assert file_meta.size == len(b"file bytes")
    assert text_meta.kind == "text"
    assert text_meta.filename is None
    assert text_meta.size is None
    assert link_meta.kind == "link"


async def test_info_returns_aware_utc_expiry() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("x", expire=600)
        meta = await ms.info(clip.code)
    assert isinstance(meta, ClipMeta)
    assert meta.expires_at.tzinfo is not None
    assert meta.expired is False


async def test_receive_text_consumes_one_access() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("read me", count=3)
        got = await ms.receive(clip.code)
        after = await ms.info(clip.code)

    assert isinstance(got, ReceivedText)
    assert got.kind == "text"
    assert got.content == "read me"
    assert got.remaining_count == 2
    assert after.remaining_count == 2


async def test_receive_link_is_distinguishable_from_text() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("https://example.com/target", link=True, count=1)
        got = await ms.receive(clip.code)
    assert isinstance(got, ReceivedLink)
    assert got.kind == "link"
    assert got.content == "https://example.com/target"


async def test_receive_file_does_not_consume_and_returns_absolute_url() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(b"bytes here", filename="d.bin", count=4)
        got = await ms.receive(clip.code)
        after = await ms.info(clip.code)

    assert isinstance(got, ReceivedFile)
    assert got.filename == "d.bin"
    assert got.size == len(b"bytes here")
    assert got.remaining_count == 4
    assert after.remaining_count == 4  # resolve on a file is free
    assert got.download_url.startswith("https://fake.invalid/api/file/")
    assert f"code={clip.code}" in got.download_url
    assert "id=" in got.download_url


async def test_receive_exhausted_clip_raises_not_found() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("only once", count=1)
        await ms.receive(clip.code)
        with pytest.raises(NotFound):
            await ms.receive(clip.code)


async def test_info_still_works_when_exhausted() -> None:
    """The real server answers 200 with remaining_count 0; so does the fake."""
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("once", count=1)
        await ms.receive(clip.code)
        meta = await ms.info(clip.code)
    assert meta.remaining_count == 0
    assert meta.expired is False


async def test_expired_clip_is_gone() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("short lived", expire=1)
    # Force expiry by rewinding creation time.
    server.clips[clip.code].created_at = server.clips[clip.code].created_at.replace(year=2000)
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(NotFound):
            await ms.info(clip.code)


async def test_save_on_text_code_raises_not_a_file_without_spending() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("text body", count=3)
        with pytest.raises(NotAFile):
            await ms.save(clip.code, "/dev/null")
        meta = await ms.info(clip.code)
    assert meta.remaining_count == 3, "probing the type must not consume an access"


async def test_not_a_file_is_a_not_found_subclass() -> None:
    assert issubclass(NotAFile, NotFound)


async def test_save_on_link_code_raises_not_a_file() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("https://example.com/a", link=True, count=2)
        with pytest.raises(NotAFile):
            await ms.save(clip.code, "/dev/null")
        meta = await ms.info(clip.code)
    assert meta.remaining_count == 2


async def test_receive_unknown_code_raises_not_found() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(NotFound):
            await ms.receive("10001")
