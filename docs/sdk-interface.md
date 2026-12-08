# met-share SDK 接口设计

> 目标站点协议事实见 [clipbox-upload-research.md](clipbox-upload-research.md)。
> 本文只讲 **SDK 暴露什么、为什么这样暴露**。
> 版本：v1（`met_share.__version__` 由 `pyproject.toml` 经 `importlib.metadata` 提供，不在此重复）

## 0. 快速开始

取件码可能指向**文件、文本或链接**，而这三者的扣次规则不同。先 `info()` 探类型（不扣次），再决定动作：

```python
from met_share import info, receive, save

meta = info("72349")
match meta.kind:
    case "file":
        save("72349", "out.pdf")          # 扣 1 次
    case "text" | "link":
        print(receive("72349").content)   # 扣 1 次
```

上传：

```python
from met_share import MetShare
import asyncio

async def main() -> None:
    async with MetShare("https://box.d.mett.top:444") as ms:
        clip = await ms.send_file("report.pdf", count=50, expire=3600)
        print(clip.code, clip.pickup_url)

asyncio.run(main())
```

同步脚本一行版（绑定官方实例，不可改地址）：

```python
from met_share import send_file

clip = send_file("report.pdf", count=50)
print(clip.code)
```

---

## 1. 接口风格的十条规则

| # | 规则 | 理由 |
|---|---|---|
| 1 | **核心是显式客户端对象** `MetShare`，不是模块级全局 | 基地址、连接池、重试策略都是实例状态 |
| 2 | **纯异步，只有一个类** | `async def` 全部方法；同步能力由门面提供，不复制编排逻辑 |
| 3 | 类名不叫 `Client` | `httpx2.Client` 已占用；同名会诱导误用 |
| 4 | **基地址有默认值，无硬编码** | 默认官方实例，任意部署可通过构造参数替换 |
| 5 | **返回 frozen dataclass，不返回 dict** | 键名错误在类型检查期暴露 |
| 6 | **错误按 HTTP 状态码映射为异常**，绝不匹配 `error` 文本 | 服务端文本大小写不统一（`Invalid upload metadata` vs `invalid upload`） |
| 7 | 输入宽容：`str \| Path \| BinaryIO \| bytes` 都接受 | 上层脚本不该为了传参包一层 |
| 8 | 进度用回调，回调异常不打断传输 | 进度条炸掉不该毁掉一次 4 GiB 上传 |
| 9 | **不做隐式请求** | 每次 `resolve`/下载都影响扣次；隐式请求 = 隐式扣费 |
| 10 | 可恢复错误内建自动重试/恢复，语义错误立即抛 | 409/410/422 是协议设计好的恢复路径 |

---

## 2. 公开 API

### 2.1 `MetShare`

```python
class MetShare:
    def __init__(
        self,
        base_url: str = "https://box.d.mett.top:444",
        *,
        timeout: float = 30.0,
        verify: bool | str | ssl.SSLContext = True,
        transport: httpx2.AsyncBaseTransport | None = None,
        headers: Mapping[str, str] | None = None,
        workers: int | None = None,       # None => 用 init 响应里的 workers
        retries: int = 3,
        retry_backoff: float = 0.4,
        max_recoveries: int = 2,
        http2: bool = False,
        trust_env: bool = True,
    ) -> None: ...

    # 生命周期
    async def aclose(self) -> None: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(self, *exc: object) -> None: ...

    # 站点
    async def discover(self) -> SiteConfig: ...
    async def probe(self) -> bool: ...

    # 上传
    async def send_file(self, source, *, filename=None, count=None,
                        expire=None, progress=None) -> FileClip: ...
    async def send_text(self, text, *, link=False, count=None,
                        expire=None) -> TextClip: ...

    # 取件
    async def info(self, code: str) -> ClipMeta: ...
    async def receive(self, code: str) -> ReceivedClip: ...

    # 下载
    def stream(self, target) -> AbstractAsyncContextManager[DownloadStream]: ...
    async def save(self, target, dest, *, overwrite=False, progress=None) -> DownloadResult: ...
    async def read(self, target) -> bytes: ...
```

`@property base_url -> str` 暴露生效的基地址，便于排查。

### 2.2 同步门面（`met_share` 模块级函数）

```python
send_file(source, *, filename=None, count=None, expire=None, progress=None) -> FileClip
send_text(text, *, link=False, count=None, expire=None) -> TextClip
info(code) -> ClipMeta
receive(code) -> ReceivedClip
save(target, dest, *, overwrite=False, progress=None) -> DownloadResult
read(target) -> bytes
stream(target) -> _SyncStream          # 支持 for chunk in ...

shared() -> MetShare                    # 检查共享实例
configure(*, timeout=None, retries=None)
shutdown()
```

行为约定：

- 共享实例用 `DEFAULT_BASE`，**不可改地址**。要换站点就自己 `MetShare(other)`。
- 惰性创建；后台线程 `met-share-loop` 持有常驻事件循环；调用通过 `asyncio.run_coroutine_threadsafe` 提交，**连接池跨调用复用**。
- 不用 `asyncio.run` 每次新建循环：连发 10 个文件会建 10 次连接池。
- **`progress` 回调在 loop 线程执行，不是调用方线程**。不要在回调里碰调用方线程的 `threading.local`。已有测试固化（`test_progress_callback_runs_off_the_calling_thread`）。
- 多线程并发调用是安全的。
- `shutdown()` 已注册到 `atexit`；调用后仍可继续使用（会重建）。

### 2.3 数据类型

| 类型 | 何时出现 | 关键字段 |
|---|---|---|
| `ClipMeta` | `info()` | `kind: "file"\|"text"\|"link"`、`expired`、`remaining_count`、`max_count`、`expires_at`、`filename`/`size`（仅 file） |
| `FileClip` | `send_file()` | `code`、`pickup_url`、`download_url`、`filename`、`size`、`instant_upload` |
| `TextClip` | `send_text()` | `code`、`pickup_url`、`kind: "text"\|"link"`；**没有 `download_url`** |
| `ReceivedFile` | `receive()` on file | `download_url`、`filename`、`size`、`remaining_count` |
| `ReceivedText` / `ReceivedLink` | `receive()` on text/link | `content`、`remaining_count` |
| `DownloadResult` | `save()` | `size`、`filename`、`url`、`path`（dest 为文件对象时 `None`） |
| `Progress` | 回调参数 | `done`、`total`（可为 `None`）、`bytes_done`、`bytes_total`（可为 `None`）、`fraction` |
| `SiteConfig` | `discover()` | `site_url`、`upload_direct_first` |

全部 `frozen=True, slots=True` —— 结果不可被改成与服务端不一致。

**为什么 `FileClip` 和 `TextClip` 分开**：取件的后续动作不同（文件能下载，文本只能读内容）。用两个类型让 `match` 穷尽匹配，避免一堆 `Optional` 字段让调用方猜。

### 2.4 异常层次

```
MetShareError                       # 基类：status / message / request / response
├─ InvalidRequest            400    # 参数、sha1、filename、分片长度
├─ Unauthorized              401
├─ Forbidden                 403
├─ NotFound                  404    # 取件码不存在/过期/次数耗尽
│  └─ NotAFile                      # 拿文本/链接码去下载（继承 NotFound）
├─ UploadIncomplete          409    # 正常路径下不该看到，自动恢复后才抛
├─ UploadSessionExpired      410    # 同上
├─ TooLarge                  413
├─ HashMismatch              422    # 同上
├─ Unsupported               501
├─ UnexpectedResponse               # 2xx 但响应体无法解析
├─ RateLimited               429    # 内部已重试到上限
├─ ServerError               5xx    # 内部已重试到上限
└─ NetworkError / Timeout           # 传输层故障
SourceChanged                       # 哈希与上传之间源文件被改动
```

分类只看状态码，`message` 仅用于展示。

### 2.5 状态码处理表

| HTTP | 异常 | 自动重试 | 自动恢复 |
|---|---|---|---|
| 400 / 401 / 403 / 404 / 413 / 501 | 对应异常 | ✗ | ✗ |
| 409 | `UploadIncomplete` | ✗ | ✓ 查状态补传缺失分片 |
| 410 | `UploadSessionExpired` | ✗ | ✓ 重新 init + 重传 |
| 422 | `HashMismatch` | ✗ | ✓ 全量重传（服务端已清空分片） |
| 429 / 408 | `RateLimited` | ✓ | ✗ |
| 5xx | `ServerError` | ✓ | ✗ |
| 网络 / 超时 | `NetworkError` / `Timeout` | ✓ | ✗ |

---

## 3. 基地址可替换

| 层次 | 机制 |
|---|---|
| L1 | 构造参数 `base_url`，默认指向官方实例 |
| L3 | 服务端返回的相对 URL 一律转绝对 |
| L4 | `discover()` / `probe()` 探测站点能力 |

**没有 L2（派生实例 `with_base()`）**。理由：`httpx2.AsyncClient` 的连接池绑定在 transport 上，换 origin 必然重建整个 client，所以 `with_base()` 实际是一次全量重建。它相对 `MetShare(other, **cfg)` 只省下"抄 6 个参数"，但读起来像"共享连接池的轻量派生"，这个错觉会在排查连接数异常时浪费时间。

### 3.1 两种 URL 拼接规则（关键正确性细节）

服务端返回的 URL 是**站点根相对路径**（`/api/file/<sha1>/<name>?code=&id=`），而 SDK 自己发起的请求要尊重 base 的 path 前缀。两者必须分开处理：

| 来源 | 拼接方式 | 例子（base = `https://proxy.example/prefix`） |
|---|---|---|
| SDK 发起 | `base.join("api/...")`，**不带前导 `/`** | `https://proxy.example/prefix/api/config` |
| 服务端返回 | 只取 `scheme://host:port` 再拼接 | `https://proxy.example/api/file/...` |

混用会产出 `.../prefix/api/file/...` 这种 404 地址。已由 `test_base_with_path_prefix_still_resolves_absolute_urls_correctly` 固化。

**部署含义**：挂在子路径下的反向代理必须**同时**暴露根级路径 `/api/file/...`，因为服务端生成 URL 时不知道前缀的存在。这是服务端行为，SDK 无法修复。

---

## 4. 上传的实现要点

### 4.1 流式，不整文件入内存

| 输入 | 方式 | 并发安全 |
|---|---|---|
| `str` / `Path` / 有 `fileno()` 的文件对象 | `os.pread` | 免锁（不移动文件偏移） |
| 无 `fileno()` 的流（`BytesIO` 等） | `lock + seek + read` | 加锁 |
| `bytes` | 切片 | 免锁 |

SHA-1 分块流式计算（4 MiB 块）。

异步侧读文件是**同步阻塞**的（4 MiB pread 在 page cache 上约 1 ms），没有套 `asyncio.to_thread`——那会给每片引入线程池往返，反而更慢。

单个分片内容会被完整读进内存后才发（`workers × chunk_size`，典型约 16 MiB）：async 迭代器不可重放，流式 body 在重试时会失效。

### 4.2 不硬编码任何服务端参数

| 参数 | 来源 |
|---|---|
| `chunk_size` | `init.chunk_size`（**不暴露为参数**，用别的值必然全片 400） |
| 并发数 | `min(workers 参数 or init.workers or 4, 待传分片数)` |
| 大小上限 | 靠 413 错误码，不在客户端判断 |
| 会话 TTL | `expires_at` |

### 4.3 `count` / `expire` 的 `None` 语义

`None` → **请求体里省略该字段**，而不是下发 `0`。两者服务端行为等价（实测确认），但省略让请求体可断言、且服务端改默认值时自动跟随。

`filename` / `count` / `expire` 在 `init` 与 `complete` **两处传完全相同的值**：
- 秒传路径不走 `complete`，此时 `init` 的值生效；
- 常规路径 `complete` 的值生效。

不一致会让两条路径行为分叉。由 SDK 内部保证，调用方无需操心。

### 4.4 自动恢复

```
complete 失败
├─ 409 → GET status 取真实 uploaded_chunks（同时刷新 TTL）→ 只补缺失 → 重试 complete
├─ 410 → 重新 init（新 chunk_size/workers）→ 按新状态重传 → 重试 complete
│        若此时别人刚好传完同内容，init 直接返回 instant_upload，立即返回
└─ 422 → 服务端已清空分片 → 全量重传 → 重试 complete
```
`max_recoveries`（默认 2）耗尽后抛原异常，避免死循环。

### 4.5 源文件变更检测

路径源在哈希前后各取 `(st_size, st_mtime_ns)`，不一致抛 `SourceChanged`。422 会让服务端清空全部分片，重传代价极高，早失败划算。

---

## 5. 取件与下载

### 5.1 扣次规则（反直觉，必须显式暴露）

| 操作 | 扣次 |
|---|---|
| `info(code)` | **否** |
| `receive(code)` — 文件 | **否** |
| `receive(code)` — 文本/链接 | 是，1 次 |
| `read` / `save` / `stream`（一次 GET） | 是，1 次 |
| HTTP Range 分段 | **每段各扣 1 次** |

因此：

- `save(code, ...)` 先 `info()` 探类型（免费），非文件直接抛 `NotAFile`，**零扣次**。
- **不提供 Range / 断点续传**。给一个"续传 5 段 = 扣 5 次"的开关是陷阱。需要续传的人自己拿 `ReceivedFile.download_url` 发 Range，文档写明代价。
- `DownloadResult` / `DownloadStream` **不含剩余次数**——GET 响应里没有这个信息，凭空多查一次 `info()` 违反"不做隐式请求"。想知道就自己调 `info()`。

### 5.2 流式下载接口

三形态，一条实现（`_StreamContext`）：

```python
# 流式（唯一真正下载的实现）
async with ms.stream(code) as s:
    print(s.filename, s.size, s.content_type)   # size 可能为 None（chunked）
    async for chunk in s:
        ...

# 落地到磁盘
await ms.save(code, "out.pdf")     # 写 out.pdf.part 再 os.replace 原子落地
await ms.save(code, "out.pdf", overwrite=True)

# 小文件入内存
data = await ms.read(code)
```

**为什么是 context manager 而不是裸 async iterator**：需要"拿到响应头之后、迭代之前"的决策窗口（按 size 决定存哪、或直接放弃），且响应必须显式关闭——生成器被 GC 才关的话连接池里会留半开连接。`async with` 保证异常路径也关。

`save()` 到路径时先写 `<dest>.part` 再 `os.replace`，被中断不会留下看起来正常的截断文件；失败时清理 `.part`。写到文件对象时无原子性保证。

`overwrite` 默认 `False`（目标存在抛 `FileExistsError`）：取件交付场景里覆盖错文件比多一次调用更烦。

---

## 6. 实际测过的边界值（影响 SDK 行为）

以下都在线上站点实测，`docs/examples/` 里有可复现脚本：

| 事实 | 结果 | SDK 的处理 |
|---|---|---|
| TLS 证书 | Let's Encrypt 有效 | `verify=True` 可用，示例里的 `verify=False` 没有必要 |
| 空文件 | `total_chunks=0`，直接 complete 成功 | 跳过全部 PUT |
| 大小上限 | `5242880000` 通过，`+1` → 413 | 不硬编码 |
| `count=0` / `expire=0` | 服务端取默认，200 | 用 `None` 省略字段 |
| 大写 SHA-1 | 接受（服务端 lower） | 客户端统一 lower |
| 未知 upload id | **410**，不是 404 | 410 必须能触发 re-init |
| 同 SHA-1 重复 init | 复用同一 session | 续传依赖这一点 |
| 文件 Range | 每段各扣 1 次 | 不做续传 |
| **`HEAD` 下载 URL** | **404** | 不能靠 HEAD 拿大小/存在性，只能 info/resolve |
| 未知 `/api/*` 路径 | 404 JSON | 研究文档 §2 的"200+HTML"陷阱只在非 `/api` 路径 |
| 文本次数耗尽后 `/api/text/:sha1` | 仍 200 可读 | SDK **不包装**该接口（见 §7） |

---

## 7. 刻意不做的事

| 不做 | 理由 |
|---|---|
| 暴露 `chunk_size` 参数 | 服务端按自己的值校验每片精确长度，别的值必然 400 |
| 断点续传下载 | 每个 Range 扣 1 次，是陷阱不是功能 |
| 包装 `GET /api/text/:sha1` | 只需文本 SHA-1 即可绕过取件码和次数限制永久读取（研究文档 §8.2，实测确认）。这是服务端取舍，不是 SDK 该提供的便捷接口 |
| 自动从 `count` 推断"无限" | `0`/省略都是取默认值，不是无限 |
| `with_base()` 派生实例 | 见 §3 |
| pydantic | 见 §8 |

---

## 8. 为什么不用 pydantic

1. **Termux 分发**。当前整条依赖链（`httpx2` / `httpcore2` / `anyio` / `h11` / `wsproto` / `idna` / `truststore`）**全是纯 Python，零编译扩展**。加 `pydantic` 会引入 `pydantic_core`(.so)，成为依赖树里唯一需要预编译轮子的包。
2. **收益小**。响应结构只有 6 个，全部由同一个服务端产生，字段稳定。手写解析约 200 行，且能给更好的错误信息（`resolve response is missing 'content'` vs 嵌套 `ValidationError`）。
3. **校验语义由异常层承担**。真正的价值（校验不可信外部输入）在这里被削弱——输入来自我们自己的 `init`/`complete`。

补偿：解析全部集中在 `_protocol.py`，每个响应一个 `parse_xxx()` 纯函数；未知字段忽略（前向兼容），缺必需字段抛 `UnexpectedResponse`。要换 pydantic 只需重写这些函数。

重新考虑的触发条件：开始对外提供 MCP server，或接受用户自建服务端（那时才真需要校验不可信 JSON）。

---

## 9. Python 版本

| 项 | 值 |
|---|---|
| `requires-python` | `>=3.14` |
| `.python-version` | `3.14`（本地 venv 实测通过） |
| ruff `target-version` | `py314` |

目标是最低支持版本而非开发版本，因为 `target-version` 同时控制"不能用什么语法"和"建议用什么语法"。

依赖下限：`httpx2 2.16.0` / `httpcore2 2.16.0` 均声明 `Requires-Python: >=3.11`，理论上 3.11 可用；曾实测把 `requires-python` 降到 `>=3.11` 后 `uv lock` 解析出的 16 个包版本**完全不变**，只在锁文件里多了两个 marker。当前按项目决定保持 `>=3.14`，未在 3.11 实跑过。

---

## 10. 测试策略

### 10.1 有状态假服务器

`tests/fake_clipbox.py` 基于 `httpx2.MockTransport` 实现内存版 ClipBox。**为什么不用静态 stub**：SDK 的核心价值是自动恢复，而证明"恢复时确实只重发了缺失分片"需要服务器记住状态。

复刻的服务端行为（全部对照源码核对过）：

- `count`/`expire` 的 `0` 回落与越界 400
- `init` 对同 digest 复用活跃会话，不重置分片
- 未知/超时 upload id → **410**
- 缺片 `complete` → 409
- digest 不符 → 422 **并清空全部分片**
- `GET /api/file/...` 校验 `code`+`id` 双参数；每次 GET 扣 1，**每个 Range 也扣 1**
- `info` 不扣次；文件 `resolve` 不扣次；文本/链接 `resolve` 扣 1
- 响应体返回**相对 URL**，以覆盖 SDK 的绝对化逻辑

故障注入：`fail_next(status, ...)`、`drop_next_connections()`、`expire_session()`、`corrupt_chunks()`、`seed_session(...)`、`register_file(...)`。

### 10.2 用例矩阵（132 项，全部通过）

| 类别 | 覆盖 |
|---|---|
| 上传 | 单/多分片、空文件、恰好整除、bytes、路径、流对象、无 `fileno()` 对象 |
| 秒传 | 零 PUT、文件名取 init 值、新 code |
| 续传 | 预置 `uploaded_chunks=[0,2]` → 只发 1、3 |
| 恢复 | 409 只补缺失 / 410 重新 init / 422 全量重发 / 恢复耗尽抛异常 |
| 重试 | 500 重试后成功 / 耗尽后抛 / 400 不重试 / 429 重试 / 连接错误包装 / 瞬时故障恢复 |
| 参数 | `None` 时 init+complete 都省略 / 显式值两处一致 / `0` 原样保留 |
| 类型 | `info` 判三种 kind / `receive` 返回三个子类型 / 文本码 `save` 抛 `NotAFile` 且零扣次 |
| 计量 | 下载扣 1 / `info` 不扣 / 文件 `resolve` 不扣 / 文本 `resolve` 扣 1 / 耗尽后 404 / 耗尽后 `info` 仍 200 |
| 流式 | 逐块产出、多块、元数据、不读 body 也关闭连接、进度字节数 |
| 下载 | 原子落地、`.part` 清理（注入中途断流）、`overwrite` 语义、文件对象无 `path` |
| 基地址 | 默认值、非法值拒绝、自定义 base 下所有 URL、相对 URL 绝对化、**path 前缀双规则** |
| 同步门面 | 往返、共享实例复用、5 线程并发、`progress` 在 loop 线程、`shutdown` 后复用、`configure` 重建 |
| 协议 | 6 个解析器的字段/缺字段、URL 绝对化、filename 清洗、kind 归一化 |
| 源 | `pread` 免锁多偏移、截断检测、mtime 变更、`iter_slices` |

### 10.3 Live 测试

`tests/test_live.py`，`@pytest.mark.live`，默认跳过，需 `MET_SHARE_LIVE=1`。

```bash
MET_SHARE_LIVE=1 MET_SHARE_BASE=https://box.d.mett.top:444 uv run pytest -m live -v
```

**会真实产生取件码并消耗站点资源**，不进 CI。已在官方实例上跑通 9 项（含跨 4 MiB 边界的多分片往返、秒传、文本/链接、原子落地、扣次断言）。

---

## 11. 包结构

```
src/met_share/
├── __init__.py      # 公开导出、__version__（读已安装的 dist 元数据）
├── _errors.py       # 异常层次 + status→exception 表
├── _models.py       # dataclass 全家
├── _protocol.py     # 纯函数：URL、请求体、响应解析（换校验库只需改这里）
├── _source.py       # 上传源：digest / pread / 变更检测
├── _retry.py        # 退避 + Retry-After
├── _client.py       # MetShare，唯一的编排实现
├── _stream.py       # DownloadStream + 进度发射
├── _sync.py         # 模块级同步门面 + 后台 loop 线程
├── _history.py      # CLI 的本地取件历史（服务端没有该接口）
└── cli.py           # 命令行（选项式，无子命令；见 cli.md）
```

**同步/异步的复用边界**：`_errors` / `_models` / `_protocol` / `_source` / `_retry` 零 I/O，完全共用；编排循环只有一份（`_client.py`），`_sync.py` 只负责提交协程，没有第二轮 I/O 逻辑。
