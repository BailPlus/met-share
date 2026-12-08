# met-share

ClipBox 取件码分享的 Python **SDK + 命令行工具**：上传文件或文本拿到五位取件码，
凭码取回内容。分片并发上传、秒传、上传续传、流式下载、原子落地，
以及 409/410/422 的自动恢复，都在库里做完了。

```console
$ met-share report.pdf
74219

$ met-share -r 74219 -O
已保存到 report.pdf（10.0 KiB）
```

## 官方服务器与上游源码

本包是 **ClipBox 的 Python 客户端实现**，与被访问的服务端是两个独立项目：

| 项 | 地址 | 说明 |
|---|---|---|
| 官方服务器 | <https://box.d.mett.top:444> | `DEFAULT_BASE`；SDK 默认站点、CLI 的 `--base-url` 默认值 |
| 上游源码仓库 | <https://github.com/MeTerminator/ClipBox> | ClipBox 本体（Go + Gin + GORM + Vue 3，MIT），协议事实的唯一依据 |

协议细节（分片大小、秒传标记、扣次规则、错误码语义）全部来自阅读上游源码与实测，
记录在 [docs/clipbox-upload-research.md](docs/clipbox-upload-research.md)。
本包不修改、不重打包上游，也不包含服务端代码。

官方服务器是公开实例，**不是你的存储**：请不要拿它当压测目标或长期归档位置，
live 测试也会在那里真实产生取件码并消耗资源。生产用途请自建 —— 见[自建部署](#自建部署)。

## 两种用法

同一个包，两个入口，共享同一套协议实现：

- **SDK**：`import met_share`。核心是异步客户端 `MetShare`，外加一层模块级同步门面
  给脚本用。适合写自动化、批处理、CI 产物分发。
- **CLI**：`met-share`。选项式，无子命令 —— 模式由你给了什么推断
  （路径 → 传文件；无路径 → 从 stdin 读文本；`-r` → 取件；`-i` → 查信息；
  `--history` → 本地历史）。适合一次性的手工收发，输出可直接接管道。

两者共用 `_client.py` 里唯一的一份上传/下载编排，CLI 不复制协议逻辑。

## 功能

**SDK**

- 异步 `MetShare`：显式客户端对象，`base_url` 可指向任意部署
- 同步门面：模块级 `send_file` / `send_text` / `info` / `receive` / `save` / `read` / `stream`，
  后台线程持有常驻事件循环，连接池跨调用复用，多线程安全
- 分片并发上传，块大小与并发数一律取服务端 `init` 响应，不硬编码
- 秒传（`instant_upload`）零字节返回
- 上传续传（不是下载续传）：只认服务端 `uploaded_chunks`，不本地记账
- 自动恢复：409 补缺失分片、410 重新 init、422 全量重传；恢复次数有上限，耗尽后抛原异常
- 可重试错误（5xx / 408 / 429 / 传输层）线性退避 + jitter，尊重 `Retry-After`
- 流式下载：`stream()` 异步上下文管理器、`save()` 原子落地（`.part` + `os.replace`）、`read()` 入内存
- 类型化返回：frozen dataclass，取件结果按 `file`/`text`/`link` 分成三个类型，`match` 可穷尽
- 异常按 HTTP 状态码映射，不匹配服务端错误文案
- 上传源变更检测（哈希前后比对 `size`/`mtime`），避免 422 后的全量重传

**CLI**

- 五种模式，选项式，无子命令
- 文本模式直接读 stdin：管道照读，终端里敲也行（Ctrl-D 结束，先给一句 stderr 提示）
- 在某个模式下无意义的选项是**硬错误**（退出码 2），不静默忽略
- 输出项 `--code/--url/--curl/--wget`，一行一项全走 stdout，可接 `xargs` / `sed`
- 中文帮助与错误文案；进度条只在 stderr 是终端时启用
- 本地历史 `--history`（服务端没有该接口，网页版存在浏览器 localStorage）
- 退出码区分用法错误（2）、运行期失败（1）、中断（130）

**尚未实现**：房间（REST / WebSocket）。进度见 [docs/roadmap.md](docs/roadmap.md)。

## 安装

```bash
pip install met-share
# 或
uv tool install met-share
```

从源码：

```bash
git clone <this-repo> && cd met-share
uv sync                 # 建 .venv 并装依赖
uv run met-share --help
```

需要 **Python 3.14+**（`requires-python = ">=3.14"`）。运行时依赖只有
`httpx2[ws]` 与 `platformdirs`，整条依赖链无编译扩展 —— 有轮子能装 CPython 就能用，
包括 Termux。

## CLI 用法

### 模式

模式**不用子命令**，由参数推断。同时给多个 → 用法错误（退出码 2）。

| 模式 | 触发条件 | 读什么 | 写什么 |
|---|---|---|---|
| 文件 | 给了位置参数 `PATH` | 该文件 | 取件码 |
| 文本 | 既没路径也没 `-r`/`-i`/`--history` | 标准输入 | 取件码 |
| 接收 | `-r/--receive CODE` | — | 内容（stdout 或文件） |
| 信息 | `-i/--info CODE` | — | 元信息字段 |
| 历史 | `--history` | 本地历史文件 | 历史行 |

### 选项

`met-share --help` 的完整输出（帮助与错误文案全中文，含 argparse 的 `用法：` 与分组标题）：

```console
$ met-share --help
用法：met-share [-h] [-l] [-c N] [-e VAL] [--code] [--url] [--curl] [--wget]
             [-r CODE] [-o PATH] [-O] [-i CODE] [--history] [--base-url URL]
             [--print-completion {bash,zsh,tcsh,fish,powershell}] [--version]
             [path]

在 ClipBox 站点间分享文件与文本，或按取件码取回内容。

位置参数:
  path                  要上传的文件路径；给了就是文件模式

选项:
  -h, --help            显示这条帮助信息并退出
  -l, --link            文本模式下创建链接（内容必须是 http/https URL）
  -c, --count N         可取件次数，0 到 2147483647；0 表示用服务端默认值
  -e, --expire VAL      有效期，可写 30（秒）或 1s/2m/3h/4d
  --code                输出取件码（无其他输出项时的默认）
  --url                 输出取件页 URL
  --curl                输出可直接执行的 curl 命令
  --wget                输出可直接执行的 wget 命令
  -r, --receive CODE    按取件码取回内容
  -o, --output PATH     取回内容写到该路径；不给则写到标准输出
  -O, --remote-name     用服务器给出的文件名写到当前目录（仅文件类型的取件码）
  -i, --info CODE       显示取件码的元信息（不扣次）
  --history             列出本地记录的取件码
  --base-url URL        站点地址，默认 https://box.d.mett.top:444
  --print-completion {bash,zsh,tcsh,fish,powershell}
                        打印指定 shell 的补全脚本并退出
  --version             显示版本号并退出

模式由参数决定：给了路径是文件模式；没给路径是文本模式（从标准输入读）；-r/-i/--history 各自单独成模式。
在某个模式下无效的选项会直接报错，而不是被忽略。

扣次提醒：-r 取文本或链接会扣 1 次；取文件时下载扣 1 次。-i 与 --history 不扣次。
```

以下是帮助里没写全的部分：

| 选项 | 有效模式 | 补充说明 |
|---|---|---|
| `-c, --count N` | 文件、文本 | `0..2147483647`。`0` = 用**服务端默认值**（当前 1000），不是「无限」 |
| `-e, --expire VAL` | 文件、文本 | 裸数字按秒，也可写 `1s` `2m` `3h` `4d`。`0` 同样表示服务端默认（当前 86400 秒 = 1 天） |
| `--code/--url/--curl/--wget` | 文件、文本 | 见下方[输出项](#输出项) |
| `-o, --output PATH` | 仅接收 | 与 `-O` 互斥 |
| `-O, --remote-name` | 仅接收 | 与 `-o` 互斥；对文本/链接码是用法错误 |
| `-i, --info CODE` | 信息 | 不扣次 |
| `--base-url URL` | 全部 | 默认 `https://box.d.mett.top:444` |
| `--print-completion SHELL` | 全部（解析阶段即退出） | 打印补全脚本，见[自动补全](#自动补全) |

在某个模式下无意义的选项是**硬错误**（退出码 2），不是静默忽略 ——
`met-share a.pdf --link` 直接报错，因为 `--link` 若被忽略，用户会以为传上去的是链接。
`-c`/`-e` 按服务端域在本地先挡一遍（越界 → 退出码 2）；文本长度、URL 合法性、
文件大小都交给服务端，避免两套规则漂移。取件码本地只校验「5 位数字」。

### 输出项

```
一项都不给        → 等价于 --code
给了任意一项      → 只输出给出的项，顺序固定：code, url, curl, wget
```

每项一行，全部写 **stdout**，不加前缀，可安全接管道；进度条与「已保存到 …」写 **stderr**。

```bash
code=$(met-share report.pdf)
met-share report.pdf --code --url | sed -n 2p     # 只取 URL
```

`--curl` / `--wget` 对文件类型用 `download_url`（直连，省一跳），对文本/链接用
`pickup_url`（302 一跳）。**两者被执行时都扣 1 次**。文件名一律单引号包裹，
内嵌 `'` 转义为 `'\''`，可原样粘进 shell。

### 常用的几条

```bash
met-share report.pdf                       # 传文件，只打印取件码
met-share report.pdf -c 50 -e 2h           # 限 50 次、2 小时
echo "构建号 20261111" | met-share         # 从 stdin 传文本
met-share                                  # 终端里直接敲，Ctrl-D 结束（Ctrl-C 取消）
echo "https://example.com/x" | met-share --link
met-share -i 74219                         # 元信息，不扣次
met-share -r 31508                         # 文本码：内容打到 stdout
met-share -r 74219 -O                      # 文件码：用服务器文件名落到当前目录
met-share report.pdf --curl                # 把命令拷给对面
met-share --history                        # 本地历史
```

`-i` 的输出形如：

```
取件码：74219
类型：文件
文件名：report.pdf
大小：10240 字节（10.0 KiB）
剩余次数：3/10
过期时间：2026-11-12 15:04:41+08:00
已过期：否
```

### 接收的落地方式

| 取件码类型 | 参数 | 行为 |
|---|---|---|
| 文件 | 无 | **二进制原样写 stdout**（把文件取到终端是陷阱） |
| 文件 | `-o PATH` / `-O` | 先写 `PATH.part` 再 `os.replace` 原子落地，中断不留半截文件 |
| 文本 / 链接 | 无 | 内容写 stdout |
| 文本 / 链接 | `-o PATH` | 内容按 UTF-8 写文件 |
| 文本 / 链接 | `-O` | 退出码 2（这类取件码没有文件名） |

`-o`/`-O` 撞到已存在的文件时**不自动改名**，直接退出码 1 —— 静默改名会让脚本拿不到预期路径。

### 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功（包含「历史为空」） |
| 1 | 运行期失败：网络错误、服务端 4xx/5xx、目标文件已存在 |
| 2 | 用法错误：模式冲突、选项越界、取件码非 5 位数字、`-o` 指向目录 |
| 130 | Ctrl-C 中断 |

```
met-share：用法错误：不能同时使用：-r、文件路径
met-share：错误：NotFound: Not found
```

### 本地历史

服务端没有历史接口，CLI 自己记：`platformdirs.user_data_dir("met-share")/history.jsonl`
（Linux 上是 `~/.local/share/met-share/history.jsonl`，只认 `XDG_DATA_HOME` 重定向）。
一行一个 JSON，发送/接收成功后各记一条，写入失败只警告、不改退出码。

```console
$ met-share --history
2026-11-11 15:12  发  64631  hist test
2026-11-11 15:10  收  58978  cli live smoke test
```

新的在上，最多显示最近 200 条；`label` 是文件名，或把文本折叠成单行后截断到 40 字符。

### 自动补全

补全脚本由 `shtab` 从同一份参数定义**在运行时生成**，不预生成、不随包发布，
所以它和 `--help` 永远不会各说一套。

```bash
# bash
eval "$(met-share --print-completion bash)"
# zsh（必须走 eval 或放进 fpath，见 docs/cli.md）
eval "$(met-share --print-completion zsh)"
# fish
met-share --print-completion fish > ~/.config/fish/completions/met-share.fish
```

想要持久生效，把上面那行 `eval` 写进 `~/.bashrc` / `~/.zshrc`；
各 shell 的安装位置见 [docs/cli.md](docs/cli.md#9-自动补全)。

补齐的内容：全部选项名、`--print-completion` 的五个 shell 名、
以及 `path` 与 `-o/--output` 的文件名。取件码不做补全 —— 那需要在每次 Tab 时
拉起一个 Python 进程去读本地历史，代价明显大于收益。

`--print-completion` 不接受空值，五个 shell 名之一必填。

完整用法见 [docs/cli.md](docs/cli.md)。

## SDK 接口

### 异步客户端 `MetShare`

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
        workers: int | None = None,          # None => 用 init 响应里的 workers
        retries: int = 3,
        retry_backoff: float = 0.4,
        max_recoveries: int = 2,
        http2: bool = False,
        trust_env: bool = True,
    ) -> None: ...

    @property
    def base_url(self) -> str: ...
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
    async def save(self, target, dest, *, overwrite=False,
                   progress=None) -> DownloadResult: ...
    async def read(self, target) -> bytes: ...
```

| 方法 | 扣次 | 说明 |
|---|---|---|
| `send_file(source, ...)` | 否 | `source` 接受 `str` / `Path` / `BinaryIO` / `bytes`；返回 `FileClip` |
| `send_text(text, link=False)` | 否 | 返回 `TextClip`；`link=True` 创建链接类型 |
| `info(code)` | 否 | 返回 `ClipMeta`，先用它探类型 |
| `receive(code)` | 文件否 / 文本链接 1 次 | 返回 `ReceivedFile` / `ReceivedText` / `ReceivedLink` |
| `stream(target)` | 1 次/GET | `async with` + `async for`，逐块；不读 body 也能正确关连接 |
| `save(target, dest)` | 1 次/GET | 路径时走 `.part` 原子落地；`overwrite=False` 默认 |
| `read(target)` | 1 次/GET | 入内存，只适合小文件 |
| `discover()` / `probe()` | 否 | 读 `/api/config`、探直连上传可用性（仅供参考，SDK 不据此路由） |

`target` 统一接受 `str`（取件码）/ `FileClip` / `ReceivedFile`。传取件码给
`save`/`read`/`stream` 时先 `info()` 探类型，非文件直接抛 `NotAFile` 且**零扣次**。

`count` / `expire` 传 `None` 表示**在请求体里省略该字段**（服务端取默认值），
而不是下发 `0`；两个值在 `init` 与 `complete` 两处保证一致。

`progress` 回调收到 `Progress`，回调抛异常**不会中断传输**。

### 同步门面

```python
def send_file(source, *, filename=None, count=None, expire=None, progress=None) -> FileClip: ...
def send_text(text, *, link=False, count=None, expire=None) -> TextClip: ...
def info(code: str) -> ClipMeta: ...
def receive(code: str) -> ReceivedClip: ...
def save(target, dest, *, overwrite=False, progress=None) -> DownloadResult: ...
def read(target) -> bytes: ...
def stream(target) -> _SyncStream: ...      # with ... as s: for chunk in s: ...

def shared() -> MetShare: ...              # 检查共享实例
def configure(*, timeout=None, retries=None) -> None: ...
def shutdown() -> None: ...                # 已注册 atexit，可重复调用
```

约定：

- 共享实例**硬绑** `DEFAULT_BASE`，不可改地址；要换站点自己 `MetShare(other)`。
  一个偷偷连到别处的全局实例，比多写三行代码更糟。
- 惰性创建；后台线程 `met-share-loop` 持有常驻事件循环，调用经
  `asyncio.run_coroutine_threadsafe` 提交，**连接池跨调用复用**（不是每次 `asyncio.run`）。
- **`progress` 回调在 loop 线程执行，不是调用方线程**，不要在里面碰调用方的
  `threading.local`。
- 多线程并发调用安全。

### 快速上手

异步：

```python
import asyncio
from met_share import MetShare

async def main() -> None:
    async with MetShare() as ms:              # 默认官方实例
        clip = await ms.send_file("report.pdf", count=50, expire=3600)
        print(clip.code, clip.pickup_url)

        meta = await ms.info(clip.code)        # 不扣次
        print(meta.kind, meta.remaining_count)

        result = await ms.save(clip.code, "out.pdf")
        print(result.path, result.size)

asyncio.run(main())
```

同步：

```python
from met_share import info, receive, save

meta = info("72349")            # 探类型，不扣次
match meta.kind:
    case "file":
        save("72349", "out.pdf")          # 扣 1 次
    case "text" | "link":
        print(receive("72349").content)   # 扣 1 次
```

流式下载：

```python
async with ms.stream(code) as s:
    print(s.filename, s.size, s.content_type)   # size 可能为 None（chunked）
    async for chunk in s:
        ...
```

### 数据类型

全部 `frozen=True, slots=True` —— 结果不可被改成与服务端不一致。

| 类型 | 何时出现 | 关键字段 |
|---|---|---|
| `ClipMeta` | `info()` | `code`、`kind`、`expired`、`remaining_count`、`max_count`、`expires_at`、`filename`/`size`（仅 file） |
| `FileClip` | `send_file()` | `code`、`pickup_url`、`download_url`、`filename`、`size`、`instant_upload` |
| `TextClip` | `send_text()` | `code`、`pickup_url`、`kind`（`text`/`link`）；**没有 `download_url`** |
| `ReceivedFile` | 文件取件 | `download_url`、`filename`、`size`、`remaining_count` |
| `ReceivedText` / `ReceivedLink` | 文本/链接取件 | `content`、`remaining_count` |
| `DownloadResult` | `save()` | `size`、`filename`、`url`、`path`（dest 是文件对象时为 `None`） |
| `Progress` | 回调参数 | `bytes_done`、`bytes_total`（可 `None`）、`fraction`（可 `None`）、`done`、`total` |
| `SiteConfig` | `discover()` | `site_url`、`upload_direct_first` |

`FileClip` 与 `TextClip` 分开，是为了让 `match` 穷尽匹配：文件能下载，文本只能读内容。

### 异常

分类**只看 HTTP 状态码**，`message` 仅用于展示（服务端错误文案大小写不统一）。

```
MetShareError                        # 基类：status / message / request / response
├─ InvalidRequest            400
├─ Unauthorized              401
├─ Forbidden                 403
├─ NotFound                  404     # 取件码不存在/过期/次数耗尽
│  └─ NotAFile                       # 拿文本/链接码去下载
├─ UploadIncomplete          409     # 正常路径下不该看到，自动恢复后才抛
├─ UploadSessionExpired      410     # 同上
├─ TooLarge                  413
├─ HashMismatch              422     # 同上
├─ Unsupported               501
├─ RateLimited               429     # 内部已重试到上限
├─ ServerError               5xx     # 内部已重试到上限
├─ UnexpectedResponse               # 2xx 但响应体无法解析
└─ NetworkError / Timeout           # 传输层故障（Timeout 继承 NetworkError）
SourceChanged                        # 哈希与上传之间源文件被改动
```

| HTTP | 异常 | 自动重试 | 自动恢复 |
|---|---|---|---|
| 400 / 401 / 403 / 404 / 413 / 501 | 对应异常 | ✗ | ✗ |
| 409 | `UploadIncomplete` | ✗ | ✓ 查状态补传缺失分片 |
| 410 | `UploadSessionExpired` | ✗ | ✓ 重新 init + 重传 |
| 422 | `HashMismatch` | ✗ | ✓ 全量重传（服务端已清空分片） |
| 408 / 429 | `RateLimited` | ✓ | ✗ |
| 5xx | `ServerError` | ✓ | ✗ |
| 网络 / 超时 | `NetworkError` / `Timeout` | ✓ | ✗ |

完整设计取舍见 [docs/sdk-interface.md](docs/sdk-interface.md)。

## 扣次规则

这是最反直觉的部分，SDK 与 CLI 都把它显式暴露而不是藏在「便利接口」后面：

| 操作 | 扣次 |
|---|---|
| 发送（文件 / 文本 / 链接） | 否 |
| `info(code)` / `met-share -i` | 否 |
| `receive(code)` — 文件 | 否（扣在随后那次 GET） |
| `receive(code)` — 文本 / 链接 | 是，1 次 |
| `read` / `save` / `stream`（一次 GET） | 是，1 次 |
| HTTP `Range` 分段 | **每段各扣 1 次** |
| `met-share --history` | 否 |

因此本包**不提供下载续传**：一个「续传 5 段」的开关等于扣 5 次，是陷阱不是功能。
需要续传请自行拿 `ReceivedFile.download_url` 发 `Range`，代价自负。
文件下载中途失败**仍已扣次**，不退还。

另外 `count` 对**文本**不是访问控制：服务端 `/api/text/:sha1` 只要知道文本 SHA-1
就能在次数耗尽后继续读。SDK 刻意不包装这个端点。

## 自建部署

服务端部署见[上游 README](https://github.com/MeTerminator/ClipBox)。
ClipBox 默认监听 `http://127.0.0.1:5328`，所有接口都在 `/api/` 前缀下。

```python
MetShare("https://your-host")
```

```bash
met-share report.pdf --base-url https://your-host
```

服务端返回的 URL 是站点根相对路径，SDK 会以 `scheme://host:port` 为基准绝对化；
而 SDK 自己发起的请求会保留 base 的 path 前缀。**若把站点挂在反向代理的子路径下，
必须同时暴露根级 `/api/file/...`**，否则下载 404 —— 这是服务端生成 URL 时不知道前缀所致，
客户端无法修复。

## 开发

```bash
uv run pytest                        # 230 项单元测试（live 默认跳过）
uv run ruff check src/ tests/        # lint
uv run ruff format src/ tests/       # format
uv run pytest tests/test_cli.py -v   # 只跑 CLI
ty check src/ tests/                 # 类型检查（需 VIRTUAL_ENV 指向本仓库 .venv）
```

单元测试完全不联网：`tests/fake_clipbox.py` 基于 `httpx2.MockTransport` 实现了一个
有状态的 ClipBox，复刻了扣次、秒传、409/410/422 与服务端参数回落，
这样才能断言「恢复时确实只重发了缺失分片」。

live 测试**会真实产生取件码并消耗站点资源**，默认跳过，不进 CI：

```bash
MET_SHARE_LIVE=1 MET_SHARE_BASE=https://box.d.mett.top:444 uv run pytest -m live -v
```

## 文档

| 文件 | 内容 |
|---|---|
| [docs/sdk-interface.md](docs/sdk-interface.md) | SDK 暴露什么、为什么这样暴露；接口规则、异常层次、刻意不做的事 |
| [docs/cli.md](docs/cli.md) | CLI 怎么用：五种模式、输出项、落地方式、退出码 |
| [docs/clipbox-upload-research.md](docs/clipbox-upload-research.md) | 上游协议的实测事实与源码依据 |
| [docs/roadmap.md](docs/roadmap.md) | 里程碑与当前进度 |

## 许可证

MIT，见 [LICENSE](LICENSE)。

本包是独立实现，与上游 ClipBox（同样以 MIT 发布）无隶属关系。
