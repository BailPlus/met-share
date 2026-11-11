"""Synchronous facade: thread safety, shared loop, and shutdown."""

from __future__ import annotations

import threading

import pytest
from fake_clipbox import FakeClipBox

import met_share
from met_share import _sync

FAKE_BASE = "https://fake.invalid"


@pytest.fixture(autouse=True)
def clean_shared_state():
    """Keep tests isolated from the process-wide shared client."""
    _sync.shutdown()
    yield
    _sync.shutdown()


def _install(monkeypatch, server: FakeClipBox) -> None:
    """Point the module-level facade at a fake server."""

    def make(*args, **kwargs):
        kwargs.setdefault("transport", server.transport)
        kwargs.setdefault("retry_backoff", 0.0)
        return met_share.MetShare(FAKE_BASE, **kwargs)

    monkeypatch.setattr(_sync, "MetShare", make)
    monkeypatch.setattr(_sync, "DEFAULT_BASE", FAKE_BASE)


def test_send_file_and_save_roundtrip(monkeypatch, tmp_path) -> None:
    server = FakeClipBox()
    _install(monkeypatch, server)

    clip = met_share.send_file(b"sync payload", filename="s.bin", count=3)
    assert clip.size == len(b"sync payload")

    dest = tmp_path / "out.bin"
    result = met_share.save(clip.code, dest)
    assert dest.read_bytes() == b"sync payload"
    assert result.size == len(b"sync payload")

    meta = met_share.info(clip.code)
    assert meta.kind == "file"


def test_send_text_and_receive(monkeypatch) -> None:
    server = FakeClipBox()
    _install(monkeypatch, server)

    clip = met_share.send_text("sync text", count=2)
    got = met_share.receive(clip.code)
    assert got.kind == "text"
    assert got.content == "sync text"


def test_read_returns_bytes(monkeypatch) -> None:
    server = FakeClipBox()
    _install(monkeypatch, server)
    clip = met_share.send_file(b"readable", filename="r.bin")
    assert met_share.read(clip.code) == b"readable"


def test_sync_stream_iterates(monkeypatch) -> None:
    server = FakeClipBox()
    _install(monkeypatch, server)
    payload = b"streamed synchronously" * 100
    clip = met_share.send_file(payload, filename="st.bin")

    collected = bytearray()
    with met_share.stream(clip.code) as handle:
        assert handle.size == len(payload)
        assert handle.filename == "st.bin"
        for chunk in handle:
            collected.extend(chunk)
    assert bytes(collected) == payload


def test_shared_client_is_reused_across_calls(monkeypatch) -> None:
    server = FakeClipBox()
    _install(monkeypatch, server)

    met_share.send_text("first", count=1)
    first = met_share.shared()
    met_share.send_text("second", count=1)
    assert met_share.shared() is first


def test_shared_client_survives_multiple_threads(monkeypatch) -> None:
    server = FakeClipBox()
    _install(monkeypatch, server)

    results: list[str] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(5)

    def worker(index: int) -> None:
        try:
            barrier.wait(timeout=10)
            clip = met_share.send_text(f"payload-{index}", count=1)
            results.append(clip.code)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors, f"threads failed: {errors}"
    assert len(results) == 5
    assert len(set(results)) == 5, "each call must produce a distinct code"


def test_progress_callback_runs_off_the_calling_thread(monkeypatch) -> None:
    """Documented behaviour: callbacks run on the loop thread."""
    server = FakeClipBox(chunk_size=1024)
    _install(monkeypatch, server)

    caller = threading.current_thread().name
    seen: list[str] = []

    met_share.send_file(
        b"x" * 4096,
        filename="p.bin",
        count=1,
        progress=lambda _p: seen.append(threading.current_thread().name),
    )

    assert seen, "progress callback never ran"
    assert all(name != caller for name in seen), (
        f"callback should not run on the caller thread ({caller})"
    )
    assert all(name == "met-share-loop" for name in seen)


def test_shutdown_then_reuse_still_works(monkeypatch) -> None:
    server = FakeClipBox()
    _install(monkeypatch, server)

    met_share.send_text("before", count=1)
    met_share.shutdown()
    clip = met_share.send_text("after", count=1)
    assert clip.code


def test_configure_rebuilds_client(monkeypatch) -> None:
    server = FakeClipBox()
    _install(monkeypatch, server)

    met_share.send_text("warm", count=1)
    before = met_share.shared()
    met_share.configure(timeout=99.0, retries=1)
    after = met_share.shared()
    assert after is not before
    assert met_share.send_text("still works", count=1).code


def test_sync_error_types_match_async(monkeypatch) -> None:
    from met_share import NotFound

    server = FakeClipBox()
    _install(monkeypatch, server)

    with pytest.raises(NotFound):
        met_share.info("99999")
