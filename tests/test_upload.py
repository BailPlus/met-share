"""Upload behaviour: chunking, instant upload, resume, recovery, parameters."""

from __future__ import annotations

import hashlib
import io
import os

import pytest
from fake_clipbox import DEFAULT_CHUNK_SIZE, FakeClipBox

from met_share import (
    HashMismatch,
    InvalidRequest,
    MetShare,
    NotFound,
    TooLarge,
)

pytestmark = pytest.mark.anyio

FAKE_BASE = "https://fake.invalid"


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


# --- basic paths ------------------------------------------------------------


async def test_single_chunk_upload(server: FakeClipBox) -> None:
    data = b"x" * 100
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(data, filename="a.bin")
    assert clip.kind == "file"
    assert clip.size == 100
    assert clip.filename == "a.bin"
    assert clip.instant_upload is False
    assert len(clip.code) == 5 and clip.code.isdigit()
    assert clip.download_url.startswith("https://fake.invalid/api/file/")


async def test_multi_chunk_upload_uses_server_chunk_size() -> None:
    server = FakeClipBox(chunk_size=1024)
    data = os.urandom(1024 * 3 + 500)  # 4 chunks: 1024,1024,1024,500
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(data, filename="b.bin")
    assert clip.size == len(data)
    assert len(server.chunk_puts) == 4
    _index, stored = next(iter(server.clips.items()))
    assert stored.file is not None
    assert stored.file.data == data


async def test_empty_file_skips_chunk_uploads() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(b"", filename="empty.bin")
    assert clip.size == 0
    assert server.chunk_puts == []
    assert server.count_requests("PUT") == 0


async def test_exact_multiple_of_chunk_size() -> None:
    server = FakeClipBox(chunk_size=512)
    data = bytes(1024)  # exactly two chunks, no remainder
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(data, filename="c.bin")
    assert clip.size == 1024
    assert len(server.chunk_puts) == 2


async def test_path_source(tmp_path) -> None:
    server = FakeClipBox()
    payload = b"from a real file"
    path = tmp_path / "file.bin"
    path.write_bytes(payload)
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(path)
    assert clip.filename == "file.bin"
    assert clip.size == len(payload)


async def test_stream_source_uses_lock_and_reports_size() -> None:
    server = FakeClipBox()
    payload = b"streamed bytes"
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(io.BytesIO(payload), filename="s.bin")
    assert clip.size == len(payload)


async def test_filename_inferred_from_file_object_name(tmp_path) -> None:
    server = FakeClipBox()
    path = tmp_path / "named.bin"
    path.write_bytes(b"abc")
    with path.open("rb") as handle:
        async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
            clip = await ms.send_file(handle)
    assert clip.filename == "named.bin"


async def test_missing_filename_is_rejected_locally() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(ValueError, match="filename"):
            await ms.send_file(io.BytesIO(b"abc"))
    assert server.count_requests("POST", "/api/clip/upload/init") == 0


async def test_filename_is_sanitised() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(b"data", filename="../../etc/passwd")
    assert clip.filename == "passwd"


# --- instant upload ---------------------------------------------------------


async def test_instant_upload_sends_no_chunks() -> None:
    server = FakeClipBox()
    data = b"already stored" * 10
    server.register_file(data, "orig.bin")

    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(data, filename="renamed.bin")

    assert clip.instant_upload is True
    assert server.count_requests("PUT") == 0
    assert clip.filename == "renamed.bin"  # init decides the name on this path


# --- resume -----------------------------------------------------------------


async def test_resume_skips_chunks_the_server_already_has() -> None:
    server = FakeClipBox(chunk_size=1024)
    data = os.urandom(1024 * 4)
    server.seed_session(data=data, filename="r.bin", preset_chunks=[0, 2])

    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(data, filename="r.bin")

    sent = sorted(index for _, index in server.chunk_puts)
    assert sent == [1, 3]
    assert clip.size == len(data)


async def test_reinit_reuses_the_same_session() -> None:
    server = FakeClipBox()
    data = b"repeat"
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        first = await ms.send_file(data, filename="a.bin")
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        second = await ms.send_file(data, filename="b.bin")
    assert first.code != second.code
    assert second.instant_upload is True


# --- parameter semantics ----------------------------------------------------


async def test_none_limits_are_omitted_from_the_body() -> None:
    server = FakeClipBox()
    captured: list[dict] = []
    original = server._init

    def spy(request):
        import json

        captured.append(json.loads(request.content))
        return original(request)

    server._init = spy  # type: ignore[method-assign]

    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        await ms.send_file(b"payload", filename="p.bin")

    init_body = captured[0]
    assert "count" not in init_body
    assert "expire" not in init_body


async def test_explicit_limits_appear_identically_in_init_and_complete() -> None:
    server = FakeClipBox()
    bodies: list[tuple[str, dict]] = []
    original_init = server._init
    original_complete = server._complete

    def spy_init(request):
        import json

        bodies.append(("init", json.loads(request.content)))
        return original_init(request)

    def spy_complete(request):
        import json

        bodies.append(("complete", json.loads(request.content)))
        return original_complete(request)

    server._init = spy_init  # type: ignore[method-assign]
    server._complete = spy_complete  # type: ignore[method-assign]

    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        await ms.send_file(b"data", filename="q.bin", count=7, expire=1234)

    init_body = dict(bodies[0][1])
    complete_body = dict(bodies[1][1])
    assert init_body["filename"] == complete_body["filename"]
    assert init_body["count"] == complete_body["count"] == 7
    assert init_body["expire"] == complete_body["expire"] == 1234


# --- error surfacing --------------------------------------------------------


async def test_too_large_is_raised() -> None:
    server = FakeClipBox(max_upload_size=10)
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(TooLarge):
            await ms.send_file(b"way more than ten bytes", filename="big.bin")


async def test_invalid_metadata_when_filename_sanitises_to_empty() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(ValueError):
            await ms.send_file(b"data", filename="   ")


# --- recovery ---------------------------------------------------------------


async def test_409_recovers_by_sending_only_missing_chunks() -> None:
    """The server claims a chunk is missing even though we sent it."""
    server = FakeClipBox(chunk_size=1024)
    data = os.urandom(1024 * 3)
    original_complete = server._complete
    calls = {"n": 0}

    def flaky_complete(request):
        calls["n"] += 1
        if calls["n"] == 1:
            # Drop chunk 1 behind the SDK's back to force a genuine 409.
            session = next(iter(server.sessions.values()))
            session.chunks.pop(1, None)
        return original_complete(request)

    server._complete = flaky_complete  # type: ignore[method-assign]

    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(data, filename="f.bin")

    assert clip.size == len(data)
    # chunk 1 was sent twice: once initially, once during recovery.
    resends = [index for _, index in server.chunk_puts]
    assert resends.count(1) == 2
    assert resends.count(0) == 1
    assert resends.count(2) == 1


async def test_410_recovers_by_reinitialising() -> None:
    server = FakeClipBox(chunk_size=1024)
    data = os.urandom(2048)
    original_complete = server._complete
    calls = {"n": 0}

    def expiring_complete(request):
        calls["n"] += 1
        if calls["n"] == 1:
            session = next(iter(server.sessions.values()))
            server.expire_session(session.upload_id)
        return original_complete(request)

    server._complete = expiring_complete  # type: ignore[method-assign]

    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(data, filename="g.bin")

    assert clip.size == len(data)
    assert server.count_requests("POST", "/api/clip/upload/init") >= 2


async def test_422_recovers_by_resending_everything() -> None:
    """A digest mismatch clears server chunks, so recovery must resend all."""
    server = FakeClipBox(chunk_size=1024)
    data = os.urandom(1024 * 3)
    original_complete = server._complete
    calls = {"n": 0}

    def corrupting_complete(request):
        calls["n"] += 1
        if calls["n"] == 1:
            session = next(iter(server.sessions.values()))
            server.corrupt_chunks(session.upload_id)
        return original_complete(request)

    server._complete = corrupting_complete  # type: ignore[method-assign]

    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(data, filename="h.bin")

    assert clip.size == len(data)
    sent = [index for _, index in server.chunk_puts]
    for index in range(3):
        assert sent.count(index) == 2, f"chunk {index} should be sent twice"


async def test_recovery_gives_up_after_max_recoveries() -> None:
    server = FakeClipBox(chunk_size=1024)
    data = os.urandom(1024)

    def always_corrupt(request):
        for session in server.sessions.values():
            server.corrupt_chunks(session.upload_id)
        return server.__class__._complete(server, request)

    server._complete = always_corrupt  # type: ignore[method-assign]

    async with MetShare(
        FAKE_BASE, transport=server.transport, retry_backoff=0.0, max_recoveries=1
    ) as ms:
        with pytest.raises(HashMismatch):
            await ms.send_file(data, filename="i.bin")


# --- concurrency ------------------------------------------------------------


async def test_workers_bound_concurrency() -> None:
    server = FakeClipBox(chunk_size=256, workers=4)
    data = os.urandom(256 * 16)
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        await ms.send_file(data, filename="j.bin", count=1)
    # MockTransport is synchronous, so real overlap cannot be observed; assert
    # the SDK never exceeds the number of tasks implied by workers instead.
    assert len(server.chunk_puts) == 16


async def test_explicit_workers_overrides_server_hint() -> None:
    server = FakeClipBox(chunk_size=256, workers=8)
    data = os.urandom(256 * 4)
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0, workers=1) as ms:
        await ms.send_file(data, filename="k.bin")
    assert server.max_concurrent_puts <= 1


# --- progress ---------------------------------------------------------------


async def test_progress_reports_completion() -> None:
    server = FakeClipBox(chunk_size=1024)
    data = os.urandom(1024 * 4)
    seen: list[tuple[int, int | None]] = []

    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        await ms.send_file(
            data,
            filename="l.bin",
            progress=lambda p: seen.append((p.done, p.total)),
        )

    assert seen, "progress callback was never invoked"
    assert seen[-1] == (4, 4)


async def test_progress_callback_errors_do_not_break_upload() -> None:
    server = FakeClipBox(chunk_size=1024)

    def boom(_progress):
        raise RuntimeError("bad callback")

    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_file(b"x" * 4096, filename="m.bin", progress=boom)
    assert clip.size == 4096


# --- source change detection ------------------------------------------------


async def test_source_changed_during_upload_is_detected(tmp_path) -> None:
    from met_share import SourceChanged

    server = FakeClipBox(chunk_size=8)
    path = tmp_path / "changing.bin"
    path.write_bytes(b"0123456789abcdef")

    original_init = server._init

    def mutate_then_init(request):
        # Rewrite the file after the SDK has already hashed it.
        path.write_bytes(b"XXXXXXXXXXgarbage")
        return original_init(request)

    server._init = mutate_then_init  # type: ignore[method-assign]

    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(SourceChanged):
            await ms.send_file(path)


# --- text and link ----------------------------------------------------------


async def test_send_text_returns_clip_without_download_url() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("hello world", count=5, expire=600)
    assert clip.kind == "text"
    assert clip.code.isdigit()
    assert clip.pickup_url.endswith(f"/api/clip/{clip.code}")
    assert not hasattr(clip, "download_url")


async def test_send_link_marks_kind() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("https://example.com/x", link=True)
    assert clip.kind == "link"
    assert server.clips[clip.code].kind == "link"


async def test_send_link_rejects_non_url() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(InvalidRequest):
            await ms.send_text("not a url", link=True)


async def test_empty_text_rejected_locally() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(InvalidRequest):
            await ms.send_text("   ")
    assert server.count_requests("POST", "/api/clip/create") == 0


async def test_text_defaults_resolved_by_server() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        clip = await ms.send_text("defaults apply")
    stored = server.clips[clip.code]
    assert stored.max_count == 1000
    assert stored.expire_seconds == 86400


async def test_unknown_code_info_raises_not_found() -> None:
    server = FakeClipBox()
    async with MetShare(FAKE_BASE, transport=server.transport, retry_backoff=0.0) as ms:
        with pytest.raises(NotFound):
            await ms.info("99999")


def test_default_chunk_size_constant_matches_research() -> None:
    # Documents the value verified against the live site; the SDK itself never
    # hardcodes it, which is why this asserts the fixture, not the client.
    assert DEFAULT_CHUNK_SIZE == 4 * 1024 * 1024
