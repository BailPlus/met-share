"""Live integration tests against a real ClipBox deployment.

Skipped unless ``MET_SHARE_LIVE=1``. These create real pickup codes and consume
real accesses, so they must never run in CI.

Run with::

    MET_SHARE_LIVE=1 MET_SHARE_BASE=https://box.d.mett.top:444 \\
        uv run pytest -m live -v
"""

from __future__ import annotations

import os
import tempfile

import pytest

from met_share import MetShare, NotFound, ReceivedFile

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("MET_SHARE_LIVE") != "1",
        reason="set MET_SHARE_LIVE=1 to run live tests against a real deployment",
    ),
]

BASE = os.environ.get("MET_SHARE_BASE", "https://box.d.mett.top:444")


@pytest.fixture
async def ms():
    async with MetShare(BASE) as client:
        yield client


async def test_connectivity(ms: MetShare) -> None:
    assert await ms.probe() is True
    config = await ms.discover()
    assert isinstance(config.upload_direct_first, bool)


async def test_multi_chunk_roundtrip(ms: MetShare) -> None:
    """Crosses the 4 MiB chunk boundary, which single-chunk tests never hit."""
    payload = os.urandom(5 * 1024 * 1024 + 40_000)
    clip = await ms.send_file(payload, filename="live-probe.bin", count=5, expire=600)
    assert len(clip.code) == 5 and clip.code.isdigit()
    assert clip.instant_upload is False

    meta = await ms.info(clip.code)
    assert meta.kind == "file"
    assert meta.size == len(payload)

    got = await ms.read(clip.code)
    assert got == payload


async def test_instant_upload_after_reupload(ms: MetShare) -> None:
    payload = os.urandom(1024)
    first = await ms.send_file(payload, filename="live-instant-a.bin", count=2, expire=600)
    second = await ms.send_file(payload, filename="live-instant-b.bin", count=2, expire=600)
    assert second.instant_upload is True
    assert second.code != first.code
    assert await ms.read(second.code) == payload


async def test_text_clip_roundtrip(ms: MetShare) -> None:
    body = f"live-probe-{os.urandom(8).hex()}"
    clip = await ms.send_text(body, count=2, expire=600)
    meta = await ms.info(clip.code)
    assert meta.kind == "text"
    got = await ms.receive(clip.code)
    assert got.kind == "text"
    assert got.content == body


async def test_link_clip_roundtrip(ms: MetShare) -> None:
    clip = await ms.send_text("https://example.com/live-probe", link=True, count=2, expire=600)
    meta = await ms.info(clip.code)
    assert meta.kind == "link"


async def test_save_to_disk_with_atomic_replace(ms: MetShare) -> None:
    payload = os.urandom(64 * 1024)
    clip = await ms.send_file(payload, filename="live-save.bin", count=3, expire=600)
    with tempfile.TemporaryDirectory() as tmp:
        dest = os.path.join(tmp, "out.bin")
        result = await ms.save(clip.code, dest)
        with open(dest, "rb") as handle:
            assert handle.read() == payload
        assert result.size == len(payload)
        assert not os.path.exists(dest + ".part")


async def test_unknown_code_is_not_found(ms: MetShare) -> None:
    with pytest.raises(NotFound):
        await ms.info("99999")


async def test_file_resolve_does_not_consume(ms: MetShare) -> None:
    clip = await ms.send_file(b"metering probe", filename="live-meter.bin", count=4, expire=600)
    before = (await ms.info(clip.code)).remaining_count
    resolved = await ms.receive(clip.code)
    assert isinstance(resolved, ReceivedFile)
    after_resolve = (await ms.info(clip.code)).remaining_count
    assert after_resolve == before

    await ms.read(clip.code)
    after_download = (await ms.info(clip.code)).remaining_count
    assert after_download == before - 1


async def test_custom_base_url_is_honoured() -> None:
    async with MetShare(BASE, timeout=60.0) as client:
        clip = await client.send_text("base url probe", count=1, expire=600)
        assert clip.pickup_url.startswith(BASE.rstrip("/"))
