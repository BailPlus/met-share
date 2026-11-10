# ClipBox 上传逻辑研究报告

> 目标站点：`https://box.mett.top:444/`
> 研究目的：为编写 SDK 提供准确的协议事实
> 研究日期：2026-11-09

## 0. 结论速览

| 问题 | 结论 |
|---|---|
| 上传需要鉴权吗 | **不需要**。无 API Key、无 Cookie、无签名、无 CSRF token |
| 上传是单请求还是分片 | **分片**，客户端按 `PUT /api/clip/upload/:uploadID/:chunk` 逐片上传 |
| 分片大小 | 服务端在 `init` 时下发，当前 **4 MiB (4194304 B)**，不要在 SDK 里硬编码 |
| 分片能否并发 | **能**。服务端每片独立落盘，`workers` 字段建议并发数（当前 4） |
| 断点续传 | **支持**。`init` 返回 `uploaded_chunks`，跳过已传分片即可 |
| 秒传 | **支持**。`init` 返回 `instant_upload: true` 时无需传任何字节 |
| 完整性校验 | 客户端算 SHA-1 → `init` 声明 → `complete` 时服务端重新计算比对，不符返回 `422` |
| 上传会话有效期 | **10 分钟**（`.activity` 文件 mtime 滑动窗口，每次操作刷新） |
| 上传大小上限 | 部署值 **5,242,880,000 B ≈ 4.88 GiB**（源码默认 500 MiB，本站被环境变量覆盖） |
| 是否需要 `Origin` 头 | HTTP 不需要；**WebSocket 握手必须带**，否则 403 |

**最终产出文件是 `POST /api/clip/upload/:id/complete` 返回的五位取件码**，不是下载直链本身。

## 1. 研究方法与可信度

三条路径交叉验证，结论一致：

1. **前端 bundle 静态分析**：`/assets/index-DjnCeieg.js`（580 KB，未混淆但压缩），提取全部 `/api/` 调用点与请求体构造逻辑。
2. **Playwright 抓真实浏览器流量**：实测上传 6 MB 文件，捕获的请求序列与手工复现完全一致，确认**没有**额外的 header、握手或加密。
3. **后端源码核对**：`https://github.com/MeTerminator/ClipBox.git`（Go + Gin + GORM）。这是最终依据，所有边界值都以源码为准。

源码依据说明本文档中的数值为「源码默认值」或「本站部署值」：

- 源码默认：`MaxUploadFileSize=500MiB`、`MaxTextSize=5MiB`、`UploadChunkSize=4MiB`、`UploadSessionTTL=10m`、`UploadWorkers=4`。
- 本站实测：`MaxUploadFileSize=5,242,880,000`、`MaxTextSize=5,242,880`（与默认一致）、其余与默认一致。

**因此 SDK 不要硬编码任何上限**，一律从响应字段或错误码动态适配，详见 §7。

## 2. 站点基本信息

```
Base URL : https://box.mett.top:444
前端      : Vue 3 SPA（History 路由，非 /api 路径一律回落到 index.html）
后端      : Go + Gin，源站端口 5328，前置 openresty 反代
数据库    : SQLite 或 MySQL（本站不可见，由部署配置决定）
存储      : 本地内容寻址目录 data/files/<stem>_<sha1><ext>
跨域      : Access-Control-Allow-Origin: *（/api/clip/upload/* 强制 *）
```

一个重要陷阱：**未知路径返回 200 + 前端 HTML，不是 404**。所以探测端点时必须校验 `content-type`，不能只看状态码。我曾据此误判 `/openapi.json`、`/healthz` 存在。

## 3. 完整上传流程

```
                 ┌─────────────────────────────────────────┐
                 │ 0. GET /api/config （可选，判断直连策略） │
                 └─────────────────────────────────────────┘
                                   │
                 ┌─────────────────▼───────────────────────┐
                 │ 1. 本地流式计算文件 SHA-1（40 位小写hex） │
                 └─────────────────┬───────────────────────┘
                                   │
                 ┌─────────────────▼───────────────────────┐
                 │ 2. POST /api/clip/upload/init            │
                 │    {filename, size, sha1, count, expire} │
                 └─────────────────┬───────────────────────┘
                                   │
              ┌────────────────────┴────────────────────┐
        instant_upload:true                     instant_upload:false
              │                                          │
      ┌───────▼────────┐                    ┌────────────▼─────────────┐
      │ 已有相同内容    │                    │ 拿到 upload_id/chunk_size │
      │ 直接得到 code   │                    │ /total_chunks/            │
      │ 无需传字节      │                    │ uploaded_chunks/workers   │
      └───────┬────────┘                    └────────────┬─────────────┘
              │                                          │
              │                             ┌────────────▼─────────────┐
              │                             │ 3. 并发 PUT 未传分片      │
              │                             │ /api/clip/upload/:id/:n   │
              │                             │ body=原始字节             │
              │                             └────────────┬─────────────┘
              │                                          │
              │                             ┌────────────▼─────────────┐
              │                             │ 4. POST .../:id/complete  │
              │                             │ 服务端重组并校验 SHA-1    │
              │                             └────────────┬─────────────┘
              └──────────────────┬───────────────────────┘
                                 │
                    ┌────────────▼─────────────┐
                    │ 得到 {code, url}          │
                    │ 把 code 交给对方取件      │
                    └──────────────────────────┘
```

### 3.1 关键认知：三个不同的标识符

初学者最容易混淆的地方，SDK 必须区分清楚：

| 标识符 | 出现位置 | 含义 |
|---|---|---|
| `upload_id` | `init` 响应 | **就是 SHA-1 的十六进制串**（源码 `Manifest.ID = hash`）。可预测，不是秘密 |
| `code` | `complete` 响应 | 五位数字取件码（10000–99999）。**这才是分享用的凭证** |
| `id` | 下载 URL 的 `&id=` | clip 的数据库自增主键。用于防止取件码被回收后旧 URL 复活 |

注意 `upload_id == sha1` 这件事有安全含义，见 §8.1。

### 3.2 `count` / `expire` 语义

- `count`：**最大取件次数**，默认 1000，合法范围 `1 .. 2^31-1`。
- `expire`：**从创建起算的有效秒数**，默认 86400（1 天），合法范围同上。
- 传 `0` 或省略 → 使用默认值（**不是**"无限"）。
- 传负数或超 `2^31-1` → `400 Invalid upload metadata`。

### 3.3 `init` 与 `complete` 谁决定 filename / count / expire

这是个真实的坑，已实测确认：

- **filename、count、expire 以 `complete` 请求体的值为准**，`init` 的值只在"秒传"路径生效。
- 因为秒传路径不会走 `complete`，此时 `init` 的 `filename` 决定文件名、`count`/`expire` 决定新 clip 的属性。
- 所以 **SDK 必须在两处传完全相同的值**，否则秒传和非秒传行为不一致。

源码依据：`completeUpload` 用 `request.Filename` / `request.Count` 构造 clip；`initUpload` 的秒传分支用 `request.Filename`。

### 3.4 `instant_upload` 的判定条件

服务端两条路径任一命中即秒传（`internal/server/server.go:initUpload`）：

1. DB 中存在未过期的、`sha1` 和 `size` 都相同的 file clip，且磁盘文件仍在（`FindReusableFile`）。
2. `FindStoredFile` 在 `data/files/` 里扫到文件名尾部匹配 `_<sha1>`、且大小一致的实体文件（兜底，含旧格式）。

**只看 SHA-1 和 size，不重新校验内容**。配合 §8.1 理解其影响。

## 4. 接口契约

### 4.1 `GET /api/config`

```json
{"site_url":"https://box.mett.top:444","upload_direct_first":true}
```

用途：前端据此决定上传请求打到源站还是当前 origin（Tauri 桌面端场景）。**SDK 一般不需要调用**，直接用用户给的 base URL 即可。

### 4.2 `GET /api/clip/upload/__direct_probe__`

```json
{"direct_upload":true}
```

固定允许跨域，用于探测上传通道可达性。SDK 可用作连通性自检。

### 4.3 `POST /api/clip/upload/init`

请求（`application/json`）：

```json
{
  "filename": "report.pdf",   // 必填，服务端会清洗，见 §5
  "size": 1234,               // 字节数，可 0
  "sha1": "<40位小写hex>",     // 必填，服务端强制小写
  "count": 1000,              // 可选，默认 1000
  "expire": 86400             // 可选，默认 86400
}
```

秒传响应 `200`：

```json
{"instant_upload": true, "code": "55595", "url": "/api/file/<sha1>/<filename>?code=55595&id=34"}
```

常规响应 `200`：

```json
{
  "instant_upload": false,
  "upload_id": "e2e7c3fb...",   // == sha1
  "chunk_size": 4194304,
  "total_chunks": 2,
  "uploaded_chunks": [],         // 已有分片索引，升序
  "expires_at": "2026-11-09T13:14:37Z",
  "workers": 4
}
```

`total_chunks` 计算方式：`ceil(size / chunk_size)`，`size=0` 时为 `0`。

### 4.4 `GET /api/clip/upload/:uploadID`

返回当前会话状态，**并刷新会话活跃时间**。字段是 `init` 常规响应的超集（额外含 `version`、`id`、`sha1`、`filename`、`size`、`created_at`）。

SDK 用途：断点续传时先查状态，避免重复 `init` 的开销。

### 4.5 `PUT /api/clip/upload/:uploadID/:chunk`

- 请求体：该分片的 **原始字节**，`Content-Type` **不被校验**（实测 `text/plain` 和无 CT 都返回 200）。
- 除最后一片外，长度必须**精确**等于 `chunk_size`。
- 最后一片长度 = `size - index * chunk_size`。
- 同片重复 PUT 是**幂等覆盖**，返回 200。
- 分片可以**乱序**上传，也可以**任意并发**。
- 成功响应：`200 {"chunk": 0, "uploaded": true}`

### 4.6 `POST /api/clip/upload/:uploadID/complete`

请求（`application/json`，filename 必填）：

```json
{"filename": "report.pdf", "count": 1000, "expire": 86400}
```

成功响应 `200`：

```json
{"code": "72349", "instant_upload": false, "url": "/api/file/<sha1>/report.pdf?code=72349&id=33"}
```

服务端在此处：依次读所有分片 → 边拼边算 SHA-1 → 比对声明的 `sha1` 和 `size` → 不符则**清空所有分片**（需重新传）并返回 422。

### 4.7 取件侧接口

| 接口 | 扣次 | 说明 |
|---|---|---|
| `GET /api/clip/:code/info` | 否 | 元数据。`expired` 字段判断是否过期 |
| `POST /api/clip/:code/resolve` | 文本/链接：是 | 返回结构化内容或 `download_url` |
| `GET /api/clip/:code` | 文本/链接：是 | 302 跳转（文本→`/api/text/:sha1`，文件→下载 URL） |
| `GET /api/file/:sha1/:filename?code=&id=` | 是 | 文件下载。`code` 和 `id` **缺一不可** |
| `GET /api/text/:sha1` | 否 | 纯文本读取 |

**扣次规则（重要且反直觉）**：

- 文件：`resolve` **不扣次**，真正的 `GET /api/file/...` 才扣。且 Range 分段请求**每段都扣一次**。
- 文本/链接：`resolve` 和 `GET /api/clip/:code` 都扣。
- `info` 永远不扣。

`GET /api/clip/:code/info` 对已耗尽次数的 clip 仍返回 200（`remaining_count: 0`），但 `resolve`/下载返回 404。

## 5. 错误码全集

源码 `writeUploadError` + 各 handler，**这是完整清单**：

| HTTP | `error` 文本 | 触发条件 |
|---|---|---|
| 400 | `Invalid upload metadata` | JSON 解析失败、缺 `filename`/`sha1`、`sha1` 格式非法、`size<0`、`count`/`expire` 越界、filename 清洗后为空 |
| 400 | `invalid upload` | `uploadID` 非合法 SHA-1、分片索引越界或为负、分片长度不符（此错误的 `error` 文本里带具体字节数） |
| 401 | `Join the room first` | 房间接口缺/错 token |
| 401 | `Incorrect room password` | 房间密码错 |
| 403 | `Only the room owner can delete it` | 非房主删房 |
| 404 | `Not found` | 取件码不存在 / 已过期 / 次数耗尽 / 下载 URL 参数不全 |
| 404 | `Room not found` | 房间不存在 |
| 409 | `upload is incomplete` | `complete` 时仍有分片缺失 |
| 410 | `upload session expired` | 会话超过 10 分钟未活动，或分片目录已被清理 |
| 413 | `File too large` | `size` 超过 `MaxUploadFileSize` |
| 413 | `Text content too large` | 文本超过 `MaxTextSize` |
| 422 | `file SHA1 mismatch` | 重组后 SHA-1 或大小与声明不符（分片已被清空） |
| 400 | `Missing content` | 文本 clip 内容为空 |
| 400 | `invalid count` / `invalid expire` | 文本 clip 的表单字段非法 |

> 注意错误文本大小写不统一（`Invalid upload metadata` vs `invalid upload`）。SDK 判断应基于**状态码**，不要匹配字符串。

WebSocket 错误码（`type:"error"`）：

| `code` | 含义 |
|---|---|
| `authentication_required` | 首帧不是 `auth` |
| `unauthorized` | token 无效（服务端随即关闭连接） |
| `invalid_message` | 消息校验失败 |
| `send_failed` | 落库失败 |
| `unknown_command` | 未知 `type` |
| `history_unavailable` | 历史读取失败 |

## 6. WebSocket 房间协议

WebSocket 是独立能力，和上传共用 clip（房间文件先走上传拿 `code`，再用 `code` 发消息）。

连接：`wss://<host>/api/rooms/:roomID/ws`

**握手必须带 `Origin` 头**（值任意，实测 `https://evil.example` 也能过——只校验存在性，不校验值）。缺 `Origin` 直接 `403`，拿不到任何业务错误。这是 SDK 最易踩的坑。

帧协议：

```jsonc
// 客户端 → 服务端
{"type":"auth","token":"..."}                                    // 必须是第一帧
{"type":"send","message":{"kind":"text","source":"user","text":"hi"}}
{"type":"send","message":{"kind":"file","source":"user","file_code":"12345"}}
{"type":"ping"}

// 服务端 → 客户端
{"type":"ready","room":{...},"messages":[...]}   // 认证成功，含最近 200 条历史
{"type":"message","message":{...}}
{"type":"presence","members":[...]}
{"type":"member_updated","member":{...}}
{"type":"room_updated","name":"...","has_password":false}
{"type":"room_deleted"}
{"type":"pong"}
{"type":"error","code":"..."}
```

行为要点：

- `ready` 后服务端会立刻广播一次 `presence`，前端可忽略重复。
- 消息**先持久化再广播**；hub 是非阻塞投递，慢客户端靠重连拉历史补齐。
- 连接建立后 10 秒内必须发 `auth`，否则超时断开。
- `source:"clipboard"` 只接受 `kind:"text"`。
- 发送非法 JSON → 服务端静默断开（close code 1000），**无错误帧**。SDK 必须自己保证 JSON 合法。
- 房间没有在线连接后**立即销毁**（消息一并删；文件保留 1 天后清理）。房主断开但房内还有人在线时，房主身份按加入顺序自动转让。
- 历史排序按 `id ASC`，最多 200 条；用 `GET /api/rooms/:id/messages?after=<lastID>` 增量补齐。

## 7. SDK 设计建议

### 7.1 必须从响应动态获取，禁止硬编码

| 参数 | 来源 | 硬编码的后果 |
|---|---|---|
| `chunk_size` | `init.chunk_size` | 服务端改配置后全部报 `invalid upload` |
| 并发数 | `init.workers` | 过高浪费带宽/触发限流，过低变慢 |
| 文件大小上限 | `413` 错误码 | 自建发布者改 `MaxUploadFileSize` 后误判 |
| 会话 TTL | `expires_at` | 配置改了续传窗口就错 |

唯一的例外：**5 位取件码格式**是源码写死的（`rand(90000)+10000`），可以当作稳定契约。

### 7.2 上传器的必要能力

```python
# 伪代码结构建议
class Uploader:
    def __init__(self, base_url, *, workers=None, chunk_size=None,
                 max_retries=3, progress=None): ...

    def upload(self, path_or_fileobj, *, filename=None,
               count=1000, expire=86400) -> ClipResult:
        """完整流程：算 SHA-1 → init → 并发传分片 → complete。
        filename/count/expire 必须同时用于 init 和 complete。
        返回 ClipResult(code, url, instant_upload, filename, size)。"""
```

关键实现点：

1. **SHA-1 必须流式算**，不能整文件读入内存。前端用 4 MiB 分块增量计算（`kA = 4194304`），SDK 保持一致。
2. **分片用文件 seek + 定长读**，同样不要全量读入内存。`total_chunks=0`（空文件）直接走 `complete`。
3. **并发度取 `min(workers, 待传分片数)`**，前端逻辑如此。
4. **分片重试 3 次、退避 400ms × 次数**（前端 `AA=3`、`i*400`）。重试是安全的，因为同片 PUT 幂等。
5. **不要把 4xx 当可重试**。只有网络错误、5xx、408、429 才重试。410 意味着会话已死，需从头 `init`。
6. **续传用 `uploaded_chunks`**，而不是自己记账。重传已存在的分片虽然幂等，但浪费流量。

### 7.3 建议的异常层次

```python
class ClipBoxError(Exception): ...
class InvalidRequest(ClipBoxError): ...      # 400
class Unauthorized(ClipBoxError): ...        # 401
class NotFound(ClipBoxError): ...            # 404
class UploadIncomplete(ClipBoxError): ...    # 409 —— 可自动补传后重试
class UploadSessionExpired(ClipBoxError):... # 410 —— 必须从头 init
class FileTooLarge(ClipBoxError): ...        # 413
class HashMismatch(ClipBoxError): ...        # 422 —— 自动重传全部
class ServerError(ClipBoxError): ...         # 5xx —— 可重试
```

`409` / `422` / `410` 这三种应内建自动恢复策略，是 SDK 的核心增值点：

- `409` → 查状态补传缺失分片 → 重试 `complete`
- `422` → 分片已被清空，重新传全部分片
- `410` → 重新 `init` 并重传

### 7.4 房间 API 的注意事项

以下四条都是实测踩出来的，全部已在 `docs/examples/verify_rooms.py` 中固化：

1. **握手必须显式带 `Origin`**。Python 的 `websockets` 和 `httpx2` 默认都不发，缺失直接 `403`，且拿不到任何业务错误码。
2. **必须调高单帧上限**。服务端允许 5 MiB 的房间文本，而 `httpx2` 默认只收 **64 KiB**（`DEFAULT_MAX_MESSAGE_SIZE_BYTES = 65_536`），`websockets` 默认 1 MiB。不调高会在收到大消息时被断开。建议 `max_message_size_bytes = MaxTextSize`。
3. **WS 与普通 HTTP 用不同的 Client 实例**。同一 `httpx2.Client` 上，若在 ws 连接存活期间再发普通 HTTP 请求，连接池可能把已升级的连接借给 HTTP 用，导致协议错乱。
4. **ws 关闭后稍等再发下一个请求**。实测关闭 ws 后立即发新请求，约 7/8 概率抛 `RemoteProtocolError: Server disconnected without sending a response`；插入 0.5s 延时后 0/6 失败。纯 HTTP 连续 20 次无此现象，说明是客户端侧时序问题而非服务端行为。

另外：房间**没有在线连接后立即销毁**（消息一并删除）。因此对同一房间的所有断言必须在同一条连接内完成，否则第二次连接会得到「房间不存在」。

## 8. 安全性观察（面向 SDK 使用者的风险提示）

以下均由源码确认，不是配置疏漏而是设计取舍。SDK 文档里应告知使用者。

### 8.1 秒传可被用于「确认某内容是否已被上传过」

`init` 只看 `sha1` + `size` 就返回 `instant_upload: true` 并给出**可用的 `code`**。这意味着任何知道某文件 SHA-1 和大小的人，无需拥有该文件即可获得一个能下载它的取件码。

影响：如果 A 上传了机密文件并把 SHA-1 泄露出去（或内容本身可被猜到），B 可以凭 SHA-1+size 拿到下载权。
缓解：SHA-1 是内容摘要，通常不公开；但 SDK 不宜把 SHA-1 当作秘密以外的额外保护层。

### 8.2 文本可绕过取件码与次数限制

`GET /api/text/:sha1` 只需文本的 SHA-1，**不需要 `code`，也不扣减次数**。

影响：知道明文（如某条公开信息）即可算出 SHA-1 并永久读取，`count`/`expire` 形同虚设。
源码依据：`getText` 走 `store.FindText`，只按 `content_hash` 查，完全不碰 `AccessCount`。

对 SDK 的含义：不要向使用者承诺"文本的访问次数/有效期是强制的"。

### 8.3 文件下载 URL 反而有较强保护

`GET /api/file/:sha1/:filename` 要求 `code` 和 `id` 同时正确，且与 clip 记录的 `sha1`/`filename` 逐字段比对。缺任一参数、`id` 不匹配、文件名不匹配都返回 404。所以 §8.1 得到的 `code` 是必要条件——泄露 SHA-1 本身不足以下载，还得拿到秒传返回的 `code`。

### 8.4 无速率限制

实测 50 次快速请求、30 次连续 `init` 均无 429。取件码空间仅 90000 个（10000–99999），**可被枚举**（每次 `info` 不扣次且返回 200/404 可区分）。这是部署层面的问题，SDK 无法修复，但值得在文档中提醒自建用户。

### 8.5 CORS 全开

`Access-Control-Allow-Origin: *`，且 `/api/clip/upload/*` 强制 `*`（源码显式覆盖）。任意网页可代表访客发起上传、读取公开内容。无 cookie 鉴权，因此不构成 CSRF 意义上的危害。

## 9. 待确认 / 已知不确定项

| 项 | 状态 |
|---|---|
| 服务端是否限流 | 源码无任何限流中间件；实测无限流。若前置 openresty 有其他规则，仅凭应用层不可见，**未能排除** |
| 本站 `MaxUploadFileSize=5,242,880,000` 的确切来源 | 源码默认 500 MiB，本站必是 env 覆盖；具体 env 值不可见，只能从边界行为反推 |
| 数据库后端 | 不可见。SQLite 与 MySQL 行为差异（如 `ConsumeAccess` 的行锁在 SQLite 下退化为串行）可能影响高并发下的扣次精度 |
| `data/files` 的实际布局 | 由源码推得 `<stem>_<sha1><ext>`，未直接读取服务器文件系统验证 |
| 前置 openresty 的请求体上限 | 未知。5 MiB 分片实测正常，更大未测 |

## 10. 附：可运行验证脚本

| 文件 | 作用 |
|---|---|
| `docs/examples/minimal_upload.py` | 上传器实现 + 21 项端到端断言（含错误码、秒传、续传、扣次、安全观察） |
| `docs/examples/verify_rooms.py` | 房间 REST + WebSocket 协议断言，含 §7.4 全部踩坑场景 |

两者均只依赖 `httpx2[ws]`（自带 `wsproto`），无需额外装 `websockets`：

```bash
uv run python docs/examples/minimal_upload.py
uv run python docs/examples/verify_rooms.py
```

`minimal_upload.py` 的关键片段（去掉错误处理；文件的实现是流式的，且含并发与重试）：

```python
import hashlib, httpx2 as httpx

BASE = "https://box.mett.top:444"
data = open("big.bin", "rb").read()          # 示例简化，生产环境应流式
sha1 = hashlib.sha1(data).hexdigest()

with httpx.Client(base_url=BASE) as c:
    init = c.post("/api/clip/upload/init", json={
        "filename": "big.bin", "size": len(data),
        "sha1": sha1, "count": 1000, "expire": 86400,
    }).json()

    if init.get("instant_upload"):
        return init["code"]

    uid, cs = init["upload_id"], init["chunk_size"]
    done = set(init["uploaded_chunks"])
    for i in range(init["total_chunks"]):
        if i in done:
            continue
        c.put(f"/api/clip/upload/{uid}/{i}",
              content=data[i*cs:(i+1)*cs],
              headers={"Content-Type": "application/octet-stream"})

    done = c.post(f"/api/clip/upload/{uid}/complete", json={
        "filename": "big.bin", "count": 1000, "expire": 86400,
    }).json()

return done["code"]
```

## 11. 参考

- 上游项目：<https://github.com/MeTerminator/ClipBox>
- 上游 API 文档：`docs/API.md`（本文档与之交叉核对无冲突，本文额外补充了实测边界值与错误码全集）
- 关键源码位置：
  - 上传会话与分片：`internal/upload/manager.go`
  - 上传 HTTP 契约：`internal/server/server.go:initUpload` / `uploadChunk` / `completeUpload`
  - 下载与取件扣次：`internal/server/server.go:getFile` / `pickupClip`
  - 房间 WebSocket：`internal/server/room_websocket.go`
  - 房间消息规则：`internal/share/service.go:SendMessage`
  - 默认配置：`internal/config/config.go:defaultFileConfig`
