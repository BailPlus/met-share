# met-share 里程碑与进度

> 便于后续会话直接读取进度。接口细节见 [sdk-interface.md](sdk-interface.md)，
> 协议事实见 [clipbox-upload-research.md](clipbox-upload-research.md)。

**当前状态：M1–M4、M7 已完成并通过验证。下一步是 M5（房间 REST）。**

## 总览

| 里程碑 | 内容 | 状态 | 验收方式 |
|---|---|---|---|
| M1 | 上传：分片、秒传、续传、409/410/422 自动恢复 | ✅ 完成 | `tests/test_upload.py`（32 项） |
| M2 | 取件：`info` / `receive` / 类型判别 / 扣次语义 | ✅ 完成 | `tests/test_pickup.py`（13 项） |
| M3 | 流式下载：`stream` / `save` / `read` / 原子落地 | ✅ 完成 | `tests/test_download.py`（14 项） |
| M4 | 模块级同步门面（后台 loop + 线程安全） | ✅ 完成 | `tests/test_sync_facade.py`（10 项） |
| M5 | 房间 REST（创建/加入/改名/改密/历史/删除/文件下载） | ⬜ 未开始 | 待补 |
| M6 | 房间 WebSocket | ⬜ 未开始 | 待补 |
| M7 | CLI（选项式，无子命令） | ✅ 完成 | `tests/test_cli.py`（62 项）+ `tests/test_history.py`（14 项） |

## M1 — 上传 ✅

- [x] `_source.py`：`os.pread` 免锁读取、流式 SHA-1、变更检测（`SourceChanged`）
- [x] `_protocol.py`：`init`/`complete` 请求体、响应解析、URL 绝对化
- [x] `_retry.py`：只重试网络/5xx/408/429，线性退避 + jitter，`Retry-After` 优先
- [x] `_client.py`：`send_file` 完整编排
- [x] 秒传路径：`instant_upload=true` 时零字节、文件名取 `init` 值
- [x] 续传：只用服务端 `uploaded_chunks`，不本地记账
- [x] 409 → 查 `GET status`（顺带刷新 TTL）→ 只补缺失
- [x] 410 → 重新 `init`；若此时命中秒传则直接返回
- [x] 422 → 全量重传（服务端已清空分片）
- [x] `max_recoveries` 上限，耗尽后抛原异常
- [x] `count`/`expire` 的 `None` → 省略字段；`init`/`complete` 两处值一致
- [x] `chunk_size` 不暴露为参数（用别的值必然全片 400）
- [x] 空文件（`total_chunks=0`）跳过全部 PUT
- [x] 并发 = `min(workers or init.workers or 4, 待传分片数)`，`TaskGroup` + `Semaphore`
- [x] 进度回调；回调异常不打断传输

**已知取舍**：单个分片整块读入内存（`workers × chunk_size`，典型约 16 MiB）。async 迭代器不可重放，流式 body 在重试时失效。

## M2 — 取件 ✅

- [x] `info(code)` 不扣次，返回 `ClipMeta`（含 `kind`）
- [x] `receive(code)` 返回 `ReceivedFile | ReceivedText | ReceivedLink` 判别联合
- [x] `send_text(text, link=False|True)` → `TextClip`
- [x] 文本空内容本地拒绝（不发请求）
- [x] 文件 `resolve` 不扣次；文本/链接 `resolve` 扣 1 次
- [x] 次数耗尽后 `receive` 抛 `NotFound`，`info` 仍返回 200

## M3 — 流式下载 ✅

- [x] `stream(target)` → async context manager，`async for` 逐块
- [x] `save(target, dest)`：路径走 `.part` + `os.replace` 原子落地；文件对象无原子性
- [x] `read(target)`：入内存（文档标注仅适合小文件）
- [x] 中途断流时清理 `.part`，目的地不出现半截文件（测试注入断流验证）
- [x] `overwrite=False` 默认，存在则抛 `FileExistsError`
- [x] `save`/`read` 传取件码时先 `info()` 探类型，非文件抛 `NotAFile` 且**零扣次**
- [x] `target` 接受 `str` / `FileClip` / `ReceivedFile`
- [x] 不读 body 也能正确关闭连接
- [x] **不提供 Range/断点续传**（每段各扣 1 次，是陷阱）

## M4 — 同步门面 ✅

- [x] 后台线程 `met-share-loop` 持有常驻事件循环，连接池跨调用复用
- [x] `send_file` / `send_text` / `info` / `receive` / `save` / `read` / `stream`
- [x] 同步版 `stream()` 支持 `for chunk in ...`
- [x] 多线程并发安全（5 线程测试固化）
- [x] `progress` 回调在 loop 线程（**已测试固化这是文档化行为**）
- [x] `shutdown()` 注册 `atexit`；调用后可继续使用（重建）
- [x] `configure(timeout=, retries=)`
- [x] 共享实例绑定 `DEFAULT_BASE`，不可改地址

**修过的真实 bug**：`_SyncStream.__exit__` 起初漏了 `await manager.__aexit__(...)`，产生 `RuntimeWarning: coroutine was never awaited` + 连接未关。已修复并由 `-W error::RuntimeWarning` 验证。

## M5 — 房间 REST ⬜

需要先补协议研究（当前 `docs/clipbox-upload-research.md` §6 只覆盖了 WebSocket 帧协议，房间 REST 的字段细节来自源码，未实测）。

- [ ] 需要研究/实测的项：
  - [ ] `POST /api/rooms` 响应结构与 `token` 一次性语义
  - [ ] 房间 ID 与取件码共用 5 位命名空间的实际冲突行为
  - [ ] `Authorization: Bearer <token>` 的完整端点覆盖
  - [ ] `GET /api/rooms/:id` 中 `online` 的依据（Hub 内存态 vs `last_seen_at` 45s 窗口）
  - [ ] `PATCH /password` 的长度限制（源码 `>= 64` runes 拒绝，与文档"小于 64"一致）
  - [ ] `GET /api/rooms/:id/messages?after=` 的 200 条上限与排序
  - [ ] 房间文件下载是否需要额外鉴权（源码走 `authenticatedRoom`）
- [ ] 设计要点（预判）：
  - [ ] `RoomSession` 对象持有 room id + token，Token 只返回一次必须保存
  - [ ] 房间无在线连接即销毁 → 所有断言须在同一条连接内完成
  - [ ] 房主自动转让：断线后按加入顺序

## M6 — 房间 WebSocket ⬜

研究文档 §6 已记录协议，实现时的硬性约束：

- [ ] **握手必须带 `Origin`**（缺失直接 403，拿不到业务错误）。实测确认：HTTP/1.1 带 Origin → 101，不带 → 403
- [ ] **必须用 HTTP/1.1**。实测：HTTP/2 升级会被 openresty 拒成 `400 not websocket protocol`。因此 ws 专用 client 需 `http1=True, http2=False`
- [ ] **调高单帧上限**。`httpx2` 默认 64 KiB，服务端允许 5 MiB 房间文本
- [ ] **WS 与普通 HTTP 用不同 client 实例**（连接池可能把已升级连接借给 HTTP）
- [ ] **ws 关闭后稍等再发请求**（实测不加延时约 7/8 概率 `RemoteProtocolError`；0.5s 延时后 0/6）
- [ ] `auth` 必须是第一帧，10 秒内不发则断开
- [ ] `source:"clipboard"` 只接受 `kind:"text"`
- [ ] 发送非法 JSON → 服务端静默断开（close 1000），无错误帧
- [ ] 断线补齐用 `GET /messages?after=<lastID>`
- [ ] 房间无在线连接后立即销毁（消息一并删；文件保留 1 天）

## M7 — CLI ✅

`src/met_share/cli.py` 与 `_history.py`；用法见 [cli.md](cli.md)。`pyproject.toml` 的
entry point 指向 `met_share.cli:main`。

**实际形态是选项式，不是子命令**：模式由参数推断（路径 → 文件；无路径 → 文本；
`-r` → 接收；`-i` → 信息；`--history` → 历史），因为
`echo x | met-share` 和 `met-share f.pdf` 都不该多打一个动词。

- [x] 文件模式：`met-share <path> [-c N] [-e VAL]` → 默认输出取件码
- [x] 文本模式：无路径时读 stdin；`-l/--link` 创建链接类型
- [x] 文本模式接受 tty 输入：stdin 是终端时先往 stderr 提示「Ctrl-D 结束」再照常读到 EOF，
      不再当用法错误（早期为了防误触发直接拒绝，交互体验太差）；管道场景不输出提示
- [x] 输出项 `--code/--url/--curl/--wget`：**一项都不给等价于 `--code`**；
      显式给出则只输出给出的项，顺序固定，一行一项，全部走 stdout
- [x] `-e` 支持 `30`（秒）与 `1s/2m/3h/4d`；`-c`/`-e` 按服务端域本地预检
- [x] 接收 `-r CODE [-o PATH | -O]`：文件无落地项时写二进制 stdout；
      `-o` 走 `.part` + `os.replace` 原子落地
- [x] `-i CODE` 元信息（中文标签、本地时区、不扣次）
- [x] `--history`：`platformdirs.user_data_dir("met-share")/history.jsonl`，
      收发都记，`XDG_DATA_HOME` 可重定向，显示新的在上、最近 200 条
- [x] `--base-url`；CLI 直接构造 `MetShare`，不走 `_sync` 门面（门面硬绑默认站点）
- [x] 模式冲突 / 越界选项 → 退出码 2（硬错误，不静默忽略）
- [x] 全部帮助与错误文案中文化（含 argparse 的 `usage:` 与分组标题）
- [x] `--qr` **不做**：用户手动把 `--url` 的输出管道给 `qr` 命令即可

**实测确认（官方实例）**：发送 → `-i` → `-r` 往返；扣次 2/2→1/2 只由 `-r` 触发；
含空格与单引号的文件名生成的 `--curl` 命令可原样执行并取回原文件；文本码的
`curl -fL <pickup_url>` 经 302 拿到内容；`-O` 撞已有文件退出码 1。

**已知取舍**：
- `--curl/--wget` 在文本模式指向 `pickup_url`（302）。链接类型的 302 目标是第三方站点，
  拿到的是网页而非链接文本。
- 文件取到终端会喷二进制（`-r` 不带 `-o`/`-O`），文档已显式警告，不做 tty 探测拦截。
- 历史文件不做 rotate。

## 维护性待办

- [ ] 若决定支持 Python 3.11，需 `uv python install 3.11` 并实跑测试（当前 `>=3.14`，仅静态兼容性已验证）
- [ ] 房间相关代码落地后，`READ_BLOCK`（下载 64 KiB）与 WS 单帧上限可能需要分开配置
- [ ] 若要对外提供 MCP server 或允许用户自建服务端，重新评估 pydantic（见 sdk-interface.md §8）

## 命令速查

```bash
uv run pytest                      # 212 项单元测试（live 自动跳过）
uv run pytest -m live -v           # live 测试（需 MET_SHARE_LIVE=1，会消耗站点资源）
MET_SHARE_LIVE=1 uv run pytest -m live -v
uv run ruff check src/ tests/      # lint
uv run ruff format src/ tests/     # format
uv run python docs/examples/minimal_upload.py   # 协议验证脚本
uv run python docs/examples/verify_rooms.py
uv run pytest tests/test_cli.py -v  # 单独跑 CLI 用例
ty check src/ tests/               # 类型检查（需 VIRTUAL_ENV 指向本仓库 .venv）
```
