"""ClipBox 最小可用上传实现 —— 用于验证 docs/clipbox-upload-research.md 的结论。

设计取舍：
- SHA-1 与分片读取都走文件 seek，不把整个文件读入内存（大文件关键）。
- filename / count / expire 在 init 与 complete 两处显式传相同值，
  因为服务端在非秒传路径只认 complete 的值。
- 分片 PUT 幂等，因此重试安全。

运行：
    uv run python docs/examples/minimal_upload.py
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import BinaryIO

import httpx2 as httpx

BASE = "https://box.d.mett.top:444"
SHA1_BLOCK = 4 * 1024 * 1024


@dataclass
class ClipResult:
    code: str
    url: str
    instant_upload: bool
    filename: str
    size: int


def sha1_of(stream: BinaryIO) -> str:
    """流式计算 SHA-1，避免整文件读入内存。"""
    hasher = hashlib.sha1()
    stream.seek(0)
    while True:
        block = stream.read(SHA1_BLOCK)
        if not block:
            break
        hasher.update(block)
    stream.seek(0)
    return hasher.hexdigest()


def upload(
    stream: BinaryIO,
    filename: str,
    size: int,
    *,
    base_url: str = BASE,
    count: int = 1000,
    expire: int = 86400,
    retries: int = 3,
    client: httpx.Client | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> ClipResult:
    owns_client = client is None
    client = client or httpx.Client(base_url=base_url, timeout=60.0, verify=False)

    try:
        digest = sha1_of(stream)
        limits = {"filename": filename, "count": count, "expire": expire}

        init = client.post(
            "/api/clip/upload/init",
            json={"size": size, "sha1": digest, **limits},
        )
        init.raise_for_status()
        init_data = init.json()

        # 秒传：内容已存在，init 的 filename/count/expire 直接生效
        if init_data.get("instant_upload"):
            return ClipResult(
                code=init_data["code"],
                url=init_data["url"],
                instant_upload=True,
                filename=filename,
                size=size,
            )

        upload_id = init_data["upload_id"]
        chunk_size = init_data["chunk_size"]
        total = init_data["total_chunks"]
        done = set(init_data["uploaded_chunks"])

        pending = [i for i in range(total) if i not in done]
        finished = len(done)

        def send_chunk(index: int) -> None:
            nonlocal finished
            offset = index * chunk_size
            length = min(chunk_size, size - offset)
            stream.seek(offset)
            payload = stream.read(length)

            last_error: Exception | None = None
            for attempt in range(1, retries + 1):
                try:
                    resp = client.put(
                        f"/api/clip/upload/{upload_id}/{index}",
                        content=payload,
                        headers={"Content-Type": "application/octet-stream"},
                    )
                    resp.raise_for_status()
                    finished += 1
                    if progress:
                        progress(finished, total)
                    return
                except (httpx.HTTPError, httpx.HTTPStatusError) as exc:
                    status = getattr(
                        getattr(exc, "response", None), "status_code", None
                    )
                    # 4xx 除了 408/429 之外重试无意义
                    if status and 400 <= status < 500 and status not in (408, 429):
                        raise
                    last_error = exc
            assert last_error is not None
            raise last_error

        if pending:
            with ThreadPoolExecutor(
                max_workers=max(1, min(init_data.get("workers") or 4, len(pending)))
            ) as pool:
                list(pool.map(send_chunk, pending))

        done_resp = client.post(f"/api/clip/upload/{upload_id}/complete", json=limits)
        done_resp.raise_for_status()
        final = done_resp.json()

        return ClipResult(
            code=final["code"],
            url=final["url"],
            instant_upload=bool(final.get("instant_upload")),
            filename=filename,
            size=size,
        )
    finally:
        if owns_client:
            client.close()


def smoke_test() -> int:
    """端到端验证文档中的关键结论。返回非零表示有断言失败。"""
    failures: list[str] = []

    def check(label: str, condition: bool, detail: str = "") -> None:
        mark = "PASS" if condition else "FAIL"
        print(f"  [{mark}] {label}{(' :: ' + detail) if detail else ''}")
        if not condition:
            failures.append(label)

    with httpx.Client(base_url=BASE, timeout=60.0, verify=False) as c:
        print("1) 连通性")
        cfg = c.get("/api/config").json()
        check("GET /api/config 返回 site_url", "site_url" in cfg, str(cfg))
        probe = c.get("/api/clip/upload/__direct_probe__").json()
        check(
            "直连探测返回 direct_upload", probe.get("direct_upload") is True, str(probe)
        )

        print("\n2) 多分片上传（约 5.2 MiB，跨越 2 片）")
        payload = os.urandom(5 * 1024 * 1024 + 40000)
        with tempfile.NamedTemporaryFile(delete=False, suffix="-probe.bin") as tmp:
            tmp.write(payload)
            path = tmp.name
        try:
            with open(path, "rb") as f:
                result = upload(f, "probe.bin", len(payload), client=c)
            check(
                "拿到 5 位取件码",
                len(result.code) == 5 and result.code.isdigit(),
                result.code,
            )
            check("非秒传路径", result.instant_upload is False)

            info = c.get(f"/api/clip/{result.code}/info").json()
            check("info.size 与源一致", info["size"] == len(payload), str(info["size"]))
            check("info.type 为 file", info["type"] == "file")

            resolved = c.post(f"/api/clip/{result.code}/resolve").json()
            before = resolved["remaining_count"]
            got = c.get(resolved["download_url"])
            check("下载内容逐字节一致", got.content == payload)
            after = c.get(f"/api/clip/{result.code}/info").json()["remaining_count"]
            check("文件下载后扣减一次", after == before - 1, f"{before} -> {after}")

            print("\n3) 秒传（同内容再 init）")
            with open(path, "rb") as f:
                again = upload(f, "renamed.bin", len(payload), client=c)
            check("返回 instant_upload", again.instant_upload is True)
            check("秒传文件名取 init 的值", again.filename == "renamed.bin")
            check(
                "秒传也拿到新 code",
                again.code != result.code,
                f"{result.code} vs {again.code}",
            )
            stolen = c.post(f"/api/clip/{again.code}/resolve").json()
            check(
                "秒传可直接下载相同内容",
                c.get(stolen["download_url"]).content == payload,
            )
        finally:
            os.unlink(path)

        print("\n4) 断点续传：init 后只传一片，再 init 应看到 uploaded_chunks")
        payload2 = os.urandom(9 * 1024 * 1024)
        digest = hashlib.sha1(payload2).hexdigest()
        meta = {
            "filename": "resume.bin",
            "size": len(payload2),
            "sha1": digest,
            "count": 1,
            "expire": 600,
        }
        init = c.post("/api/clip/upload/init", json=meta).json()
        cs = init["chunk_size"]
        c.put(
            f"/api/clip/upload/{init['upload_id']}/0",
            content=payload2[:cs],
            headers={"Content-Type": "application/octet-stream"},
        )
        resumed = c.post("/api/clip/upload/init", json=meta).json()
        check(
            "uploaded_chunks 记录已传分片",
            resumed["uploaded_chunks"] == [0],
            str(resumed["uploaded_chunks"]),
        )
        check("同一 sha1 复用同一 upload_id", resumed["upload_id"] == init["upload_id"])

        print("\n5) 错误码")
        r = c.post("/api/clip/upload/init", json={"filename": "x.bin", "count": 1})
        check("缺 sha1 -> 400", r.status_code == 400, r.text[:60])

        r = c.post(
            "/api/clip/upload/init",
            json={**meta, "sha1": "z" * 40, "filename": "bad.bin", "expire": 600},
        )
        check("非法 sha1 -> 400", r.status_code == 400, r.text[:60])

        r = c.post(
            f"/api/clip/upload/{init['upload_id']}/complete",
            json={"filename": "resume.bin", "count": 1, "expire": 600},
        )
        check("分片不全 complete -> 409", r.status_code == 409, r.text[:60])

        r = c.put(
            f"/api/clip/upload/{init['upload_id']}/0",
            content=b"short",
            headers={"Content-Type": "application/octet-stream"},
        )
        check("分片长度不符 -> 400", r.status_code == 400, r.text[:80])

        r = c.get("/api/clip/99999/info")
        check("不存在的取件码 -> 404", r.status_code == 404, r.text[:40])

        print("\n6) 声明 sha1 与实际内容不符 -> 422（分片会被清空）")
        bad_payload = os.urandom(3000)
        wrong = hashlib.sha1(b"declared-but-wrong").hexdigest()
        meta_bad = {
            "filename": "mismatch.bin",
            "size": len(bad_payload),
            "sha1": wrong,
            "count": 1,
            "expire": 600,
        }
        ib = c.post("/api/clip/upload/init", json=meta_bad).json()
        c.put(
            f"/api/clip/upload/{ib['upload_id']}/0",
            content=bad_payload,
            headers={"Content-Type": "application/octet-stream"},
        )
        rb = c.post(
            f"/api/clip/upload/{ib['upload_id']}/complete",
            json={"filename": "mismatch.bin", "count": 1, "expire": 600},
        )
        check("sha1 不符 -> 422", rb.status_code == 422, rb.text[:60])
        after = c.get(f"/api/clip/upload/{ib['upload_id']}").json()
        check(
            "422 后分片被清空",
            after.get("uploaded_chunks") == [],
            str(after.get("uploaded_chunks")),
        )

        print("\n7) 文本 clip 与 /api/text/:sha1 绕过次数")
        secret = "research-probe-" + os.urandom(8).hex()
        tc = c.post(
            "/api/clip/create", data={"content": secret, "count": "1", "expire": "600"}
        ).json()
        digest_text = hashlib.sha1(secret.encode()).hexdigest()
        raw = c.get(f"/api/text/{digest_text}")
        check(
            "凭 sha1 直接读文本（无需 code）",
            raw.status_code == 200 and raw.text == secret,
        )
        info_after = c.get(f"/api/clip/{tc['code']}/info").json()
        check(
            "且不扣减次数",
            info_after["remaining_count"] == 1,
            str(info_after["remaining_count"]),
        )

    print()
    if failures:
        print(f"失败 {len(failures)} 项: {failures}")
        return 1
    print("全部断言通过")
    return 0


if __name__ == "__main__":
    sys.exit(smoke_test())
