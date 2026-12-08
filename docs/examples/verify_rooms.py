"""验证 docs/clipbox-upload-research.md §6（WebSocket 房间协议）的结论。

只用 httpx2 自带的 websocket 支持（`httpx2[ws]`，底层是 wsproto）。

两个必须注意的坑（本脚本即是活证据）：
1. 握手必须显式带 `Origin`，否则 403 —— httpx2 默认不发 Origin。
2. httpx2 默认单帧上限 64 KiB，而房间文本上限 5 MiB，大消息会被断开，
   需显式调大 `max_message_size_bytes`。
3. 房间在没有在线连接后立即销毁，因此全部主流程断言必须在
   同一条长连接内完成。

运行：
    uv run python docs/examples/verify_rooms.py
"""

from __future__ import annotations

import io
import json
import sys
import time

import httpx2 as httpx
from httpx2.websockets import WebSocketClient
from minimal_upload import upload

BASE = "https://box.d.mett.top:444"
WS_BASE = "wss://box.d.mett.top:444"
IDENTITY = {"device": "Desktop", "os": "Linux", "browser": "Python"}


def main() -> int:
    failures: list[str] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        print(
            f"  [{'PASS' if ok else 'FAIL'}] {label}{(' :: ' + detail) if detail else ''}"
        )
        if not ok:
            failures.append(label)

    def new_room(nickname: str) -> tuple[str, str]:
        # 关闭 ws 后立刻发新请求，偶发 RemoteProtocolError
        # ("Server disconnected without sending a response")。
        # 实测：不加延时约 7/8 失败，加 0.5s 延时 0/6 失败。
        # 属客户端侧时序问题，与房间是否被销毁无关（纯 HTTP 连续 20 次无失败）。
        time.sleep(0.5)
        with httpx.Client(
            base_url=BASE,
            timeout=30.0,
            verify=False,
            limits=httpx.Limits(max_keepalive_connections=0),
        ) as fresh:
            data = fresh.post(
                "/api/rooms", json={"name": "", "nickname": nickname, **IDENTITY}
            ).json()
        if "room" not in data:
            raise RuntimeError(f"create room failed: {data}")
        return data["room"]["id"], data["token"]

    def drain_until(ws, wanted: str, tries: int = 10, timeout: float = 5.0):
        """读取事件直到出现指定 type，跳过 presence 等无关事件。"""
        for _ in range(tries):
            event = ws.receive_json(timeout=timeout)
            if event.get("type") == wanted:
                return event
        return None

    # WS 与普通 HTTP 用两个独立的 Client。
    # 若共用一个 Client，在 socket 存活期间再发普通 HTTP 请求，
    # 连接池可能把已升级为 WS 的那条连接借给 HTTP 用，导致协议错乱。
    with (
        httpx.Client(base_url=BASE, timeout=30.0, verify=False) as c,
        httpx.Client(base_url=BASE, timeout=30.0, verify=False) as ws_http,
    ):
        # 调大单帧上限：服务端允许 5 MiB 文本，而 httpx2 默认 64 KiB
        ws_client = WebSocketClient(ws_http, max_message_size_bytes=16 * 1024 * 1024)

        # ---------- 1) 创建房间 ----------
        room_id, token = new_room("probe")
        print(f"1) 创建房间 {room_id}")
        check("房间 ID 为 5 位数字", len(room_id) == 5 and room_id.isdigit(), room_id)
        check("返回一次性 token", isinstance(token, str) and len(token) > 20)
        ws_url = f"{WS_BASE}/api/rooms/{room_id}/ws"

        # ---------- 2) 握手需要 Origin ----------
        print("\n2) 握手要求：缺少 Origin 应被拒 (403)")
        # 用独立房间，避免这次失败握手影响主房间（房间无在线连接即被销毁）
        origin_room, _ = new_room("probe-origin")
        try:
            with ws_client.connect(f"{WS_BASE}/api/rooms/{origin_room}/ws"):
                check("无 Origin 被拒绝", False, "竟然连上了")
        except Exception as exc:  # noqa: BLE001
            status = getattr(getattr(exc, "response", None), "status_code", None)
            check(
                "无 Origin 被拒绝",
                status == 403,
                f"{type(exc).__name__} status={status}",
            )

        # ---------- 3) 主房间：全部断言在同一条连接内 ----------
        print("\n3) 主房间协议（单条长连接内完成）")
        with ws_client.connect(ws_url, headers={"Origin": BASE}) as ws:
            ws.send_json({"type": "auth", "token": token})
            ready = ws.receive_json(timeout=5)
            check(
                "认证返回 ready", ready.get("type") == "ready", json.dumps(ready)[:80]
            )
            check(
                "ready 含 room 与 messages",
                "room" in ready and isinstance(ready.get("messages"), list),
                f"messages={len(ready.get('messages', []))}",
            )
            check(
                "ready.room 含 current_member_id",
                "current_member_id" in ready.get("room", {}),
            )

            ws.send_json({"type": "ping"})
            check("ping -> pong", drain_until(ws, "pong") is not None)

            ws.send_json(
                {
                    "type": "send",
                    "message": {"kind": "text", "source": "user", "text": "hello"},
                }
            )
            msg = drain_until(ws, "message")
            check("收到 message 事件", msg is not None)
            if msg:
                check("文本内容与发送一致", msg["message"].get("text") == "hello")
                check(
                    "消息带 sender 与 created_at",
                    {"sender", "created_at", "id"} <= set(msg["message"]),
                )
                check(
                    "发送者昵称为 probe",
                    msg["message"]["sender"].get("nickname") == "probe",
                )

            ws.send_json(
                {
                    "type": "send",
                    "message": {
                        "kind": "file",
                        "source": "clipboard",
                        "file_code": "12345",
                    },
                }
            )
            err = drain_until(ws, "error")
            check(
                "clipboard 只接受 text",
                err is not None and err.get("code") == "invalid_message",
                json.dumps(err),
            )

            ws.send_json({"type": "nonsense"})
            err = drain_until(ws, "error")
            check(
                "未知 type -> unknown_command",
                err is not None and err.get("code") == "unknown_command",
                json.dumps(err),
            )

            # ---------- 4) 房间文件消息 ----------
            print("\n4) 房间文件消息（先上传拿 code，再发消息）")
            payload = b"room-file-content" * 40
            clip = upload(
                io.BytesIO(payload),
                "room-probe.bin",
                len(payload),
                count=1000,
                expire=31536000,
                client=c,
            )
            print(f"   已上传，取件码 {clip.code}")
            ws.send_json(
                {
                    "type": "send",
                    "message": {
                        "kind": "file",
                        "source": "user",
                        "file_code": clip.code,
                    },
                }
            )
            file_event = None
            for _ in range(10):
                event = ws.receive_json(timeout=5)
                if (
                    event.get("type") == "message"
                    and event["message"].get("kind") == "file"
                ):
                    file_event = event["message"]
                    break
            check("收到文件消息", file_event is not None)
            if file_event:
                meta = file_event["file"]
                check(
                    "文件元数据完整",
                    {"name", "sha1", "size", "mime_type", "download_url"} <= set(meta),
                    json.dumps(meta, ensure_ascii=False)[:150],
                )
                check(
                    "download_url 指向房间消息",
                    f"/api/rooms/{room_id}/messages/" in meta["download_url"],
                    meta["download_url"],
                )
                authed = c.get(
                    meta["download_url"], headers={"Authorization": f"Bearer {token}"}
                )
                check(
                    "带 token 可下载房间文件",
                    authed.status_code == 200 and authed.content == payload,
                )
                anon = c.get(meta["download_url"])
                check(
                    "无 token 下载 -> 401",
                    anon.status_code == 401,
                    str(anon.status_code),
                )

            # ---------- 5) 历史 ----------
            print("\n5) 历史接口")
            hist = c.get(
                f"/api/rooms/{room_id}/messages",
                headers={"Authorization": f"Bearer {token}"},
            ).json()
            messages = hist.get("messages", [])
            check(
                "历史返回 messages 列表",
                isinstance(messages, list),
                f"count={len(messages)}",
            )
            check("历史按 id 升序", messages == sorted(messages, key=lambda m: m["id"]))
            check(
                "历史包含刚才的文本与文件消息",
                {"text", "file"} <= {m.get("kind") for m in messages},
                str({m.get("kind") for m in messages}),
            )

            # ---------- 6) 在线状态 ----------
            print("\n6) presence 与成员")
            room_state = c.get(
                f"/api/rooms/{room_id}", headers={"Authorization": f"Bearer {token}"}
            ).json()
            me = next(
                (
                    m
                    for m in room_state["members"]
                    if m["id"] == room_state["current_member_id"]
                ),
                None,
            )
            check(
                "当前成员 online=true",
                bool(me and me["online"]),
                json.dumps(me, ensure_ascii=False)[:120] if me else "member not found",
            )
            check("当前成员 is_owner=true", bool(me and me["is_owner"]))

        # ---------- 7) 未认证发送 ----------
        print("\n7) 未认证发送：回 authentication_required 后立即断开（独立房间）")
        unauth_room, _ = new_room("probe-unauth")
        # 全新 client：主连接的 socket 已关闭，其池化条目不可再复用
        with httpx.Client(
            base_url=BASE,
            timeout=30.0,
            verify=False,
            limits=httpx.Limits(max_keepalive_connections=0),
        ) as fresh:
            fresh_ws = WebSocketClient(fresh, max_message_size_bytes=16 * 1024 * 1024)
            with fresh_ws.connect(
                f"{WS_BASE}/api/rooms/{unauth_room}/ws", headers={"Origin": BASE}
            ) as ws:
                ws.send_json(
                    {
                        "type": "send",
                        "message": {"kind": "text", "source": "user", "text": "x"},
                    }
                )
                err = ws.receive_json(timeout=5)
                check(
                    "未认证 -> authentication_required",
                    err.get("type") == "error"
                    and err.get("code") == "authentication_required",
                    json.dumps(err),
                )
                closed = False
                try:
                    ws.receive_json(timeout=5)
                except Exception:  # noqa: BLE001
                    closed = True
                check("随后连接被关闭", closed)

        # ---------- 8) 删除房间 ----------
        print("\n8) 删除房间（主房间已无在线连接，可能已被自动销毁）")
        delete = c.delete(
            f"/api/rooms/{room_id}", headers={"Authorization": f"Bearer {token}"}
        )
        # 房间在最后一条 socket 关闭后即被销毁，此时删除返回 404 属预期
        check(
            "房间已失效（404 或删除成功 204）",
            delete.status_code in (204, 404),
            str(delete.status_code),
        )
        gone = c.get(
            f"/api/rooms/{room_id}", headers={"Authorization": f"Bearer {token}"}
        )
        check("房间不可再访问", gone.status_code == 404, str(gone.status_code))

    print()
    if failures:
        print(f"失败 {len(failures)} 项: {failures}")
        return 1
    print("全部断言通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
