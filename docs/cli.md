# met-share 命令行

> 设计取舍见 [sdk-interface.md](sdk-interface.md)，协议事实见
> [clipbox-upload-research.md](clipbox-upload-research.md)。本文只讲怎么用。

## 1. 三十秒上手

```bash
# 传一个文件，默认只打印取件码
met-share report.pdf
# 74219

# 不想要网页，只想拷命令给对面
met-share report.pdf --curl
# curl -fL -o 'report.pdf' 'https://box.d.mett.top:444/api/file/<sha1>/report.pdf?code=74219&id=33'

# 传一段文字（从标准输入读，没有路径就是文本模式）
echo "构建号 20261111" | met-share
# 31508

# 终端里直接敲文本也行：Ctrl-D 结束输入，Ctrl-C 取消
met-share
# 提示：标准输入是终端，直接输入内容，按 Ctrl-D 结束后发送（Ctrl-C 取消）。
# 构建号 20261111
# 31508

# 收回来
met-share -r 31508                 # 文本直接打到标准输出
met-share -r 74219 -O              # 文件，用服务器给的文件名存到当前目录

# 查元信息（不扣次）
met-share -i 74219
# 取件码：74219
# 类型：文件
# 文件名：report.pdf
# 大小：10240 字节（10.0 KiB）
# 剩余次数：3/10
# 过期时间：2026-11-12 15:04:41+08:00
# 已过期：否
```

## 2. 五种模式

模式**不用子命令**，由参数推断。同时给多个 → 用法错误（退出码 2）。

| 模式 | 触发条件 | 读什么 | 写什么 |
|---|---|---|---|
| 文件 | 给了位置参数 `PATH` | 该文件 | 取件码 |
| 文本 | 既没路径也没 `-r`/`-i`/`--history` | 标准输入 | 取件码 |
| 接收 | `-r/--receive CODE` | — | 内容（stdout 或文件） |
| 信息 | `-i/--info CODE` | — | 元信息字段 |
| 历史 | `--history` | 本地历史文件 | 历史行 |

文本模式对 stdin 是终端还是管道一视同仁，都读到 EOF 为止（管道天然是 EOF，终端里由 **Ctrl-D** 代表）。区别只有一行提示：stdin 是终端时先往 **stderr** 写一句怎么结束输入，免得只敲 `met-share` 时看起来像卡住；管道下不输出任何提示。

**在某个模式下无意义的选项是硬错误，不是静默忽略。** 例如 `met-share a.pdf --link` 直接退出码 2：`--link` 若被忽略，用户会以为传上去的是链接。

| 选项 | 有效模式 |
|---|---|
| `-c/--count`、`-e/--expire` | 文件、文本 |
| `-l/--link` | 仅文本 |
| `--code/--url/--curl/--wget` | 文件、文本 |
| `-o/--output`、`-O/--remote-name` | 仅接收（二者互斥） |

`-h/--help`、`--version`、`--print-completion` 不参与模式推断：它们在 `parse_args` 里直接打印并退出，所以能和任何模式共存（哪怕那组参数本身是冲突的）。

## 3. 输出项

```
一项都不给        → 等价于 --code
给了任意一项      → 只输出给出的项，顺序固定：code, url, curl, wget
```

每项**一行**，全部写 **stdout**，不加前缀，所以可以放心接管道：

```bash
code=$(met-share report.pdf)
met-share report.pdf --code --url | sed -n 2p     # 只取 URL
```

进度条与人类提示（`已保存到 …`）写 **stderr**。标准输入是终端时进度条才启用，管道里不输出任何控制字符。

### 3.1 `--curl` / `--wget` 指向哪个 URL

| 类型 | URL | 说明 |
|---|---|---|
| 文件 | `download_url` = `/api/file/<sha1>/<name>?code=&id=` | 直连，省一跳 |
| 文本 / 链接 | `pickup_url` = `/api/clip/<code>` | 302 一跳 |

**两者都扣 1 次。** 文件下载必须带齐 `code` 与 `id`，缺一个 404。

链接类型的 302 目标**是第三方站点**：`curl -fL` 拿到的是那个网页，不是链接文本本身。要看链接文本用 `met-share -r <code>`。

文件名与 URL 一律用单引号包裹，内嵌 `'` 转义为 `'\''`，可直接粘进 shell。已实测：文件名含空格与单引号时，`curl` 命令在真实站点能完整取回原文件。

## 4. 参数

| 选项 | 说明 |
|---|---|
| `-c N` | 可取件次数，`0..2147483647`。`0` 表示**用服务端默认值**（当前是 1000），不是"无限" |
| `-e VAL` | 有效期。裸数字按秒；也可写 `1s` `2m` `3h` `4d`。`0` 同样表示服务端默认（当前 86400 秒 = 1 天） |
| `-o PATH` | 接收落地路径 |
| `-O` | 用**服务器给出的**文件名落到当前目录 |
| `--base-url` | 站点地址，默认 `https://box.d.mett.top:444` |
| `--print-completion SHELL` | 打印补全脚本并退出，见 [9. 自动补全](#9-自动补全) |

`-c`/`-e` 按服务端限制在本地先挡一遍（越界 → 退出码 2），不做其它本地校验：文本长度、URL 合法性、文件大小都交给服务端，避免两套规则漂移。

## 5. 接收的三种落地

| 取件码类型 | 参数 | 行为 |
|---|---|---|
| 文件 | 无 | **二进制原样写 stdout** |
| 文件 | `-o PATH` | 写 `PATH.part` 再 `os.replace` 原子落地；中断不留半截文件 |
| 文件 | `-O` | 同 `-o`，路径 = 当前目录 + 服务器文件名（经清洗，清洗后为空则报错） |
| 文本 / 链接 | 无 | 内容写 stdout |
| 文本 / 链接 | `-o PATH` | 内容按 UTF-8 写文件 |
| 文本 / 链接 | `-O` | 退出码 2（这类取件码没有文件名） |

**把文件取到终端是陷阱**：`met-share -r 74219` 会喷二进制到你的终端。想落盘就加 `-o` 或 `-O`。反过来，`-o`/`-O` 撞到已存在的文件时**不会自动改名**，而是退出码 1——静默改名会让脚本拿不到预期路径。

## 6. 扣次

| 操作 | 扣次 |
|---|---|
| 发送（任意） | 否 |
| `-i` / `--history` | 否 |
| `-r` 取文本或链接 | 1 |
| `-r` 取文件 | 1（在下载那一步） |
| `--curl`/`--wget` 输出的命令被执行 | 1 |

`-r` 取文件时中途失败**仍已扣次**，不退还。这也是 SDK 不提供 Range 断点续传的原因：每段各扣 1 次。

## 7. 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功（包含"历史为空"） |
| 1 | 运行期失败：网络错误、服务端 4xx/5xx、目标文件已存在 |
| 2 | 用法错误：模式冲突、选项越界、取件码非 5 位数字、`-o` 指向目录 |
| 130 | Ctrl-C 中断 |

错误统一写 stderr，格式：

```
met-share：用法错误：不能同时使用：-r、文件路径
met-share：错误：NotFound: Not found
```

## 8. 本地历史

服务端**没有**历史接口（网页版把它存在浏览器 `localStorage` 里），所以 CLI 自己记。

- 位置：`platformdirs.user_data_dir("met-share")/history.jsonl`，Linux 上是 `~/.local/share/met-share/history.jsonl`
- 重定向：只用标准的 `XDG_DATA_HOME`，不额外发明环境变量
- 记录时机：发送成功、接收成功之后各一行；**写入失败只警告**，退出码不变（比如数据目录只读）
- 格式：一行一个 JSON

```json
{"ts": "2026-11-11T07:12:08.876584+00:00", "direction": "send", "code": "64631", "kind": "text", "label": "hist test"}
```

`label` 是文件名，或把文本折叠成单行后截断到 40 字符。

`--history` 的显示是**新的在上**，最多最近 200 条：

```
2026-11-11 15:12  发  64631  hist test
2026-11-11 15:10  收  58978  cli live smoke test
```

不自动清理文件本身（每条约 100 字节，增长极慢）。

## 9. 自动补全

```bash
met-share --print-completion bash|zsh|tcsh|fish|powershell
```

脚本由 [`shtab`](https://github.com/tqdm/shtab) 在运行时从同一份 argparse 定义生成，**不预生成、不进 wheel**。原因是预生成的脚本等于参数表的第二份拷贝，加一个选项就会失真，而没有任何测试会察觉；现在补全面和 `--help` 由同一个 `_build_parser()` 决定，结构上不可能漂移。

`--print-completion` 在 `parse_args` 内部就打印并 `exit(0)`，早于模式推断——所以它不与任何模式冲突，`met-share -r 12345 a.pdf --print-completion bash` 也照样能出脚本（shell 补全时就是这么调的）。

能补什么：

| 位置 | 补全内容 |
|---|---|
| 任意 `-` 开头 | 全部选项名（长短形式都补） |
| `--print-completion` 之后 | 五个 shell 名 |
| `path` 位置参数 | 文件名 |
| `-o/--output` 之后 | 文件名 |
| `-r/--receive`、`-i/--info` 之后 | 不补 |

取件码不补是刻意的：要在每次 Tab 时拉起一个 Python 进程去读本地历史，约 80 ms，手感代价明显大于收益。

### 9.1 一次性试用

```bash
eval "$(met-share --print-completion bash)"
eval "$(met-share --print-completion zsh)"
```

只影响当前 shell，关掉即失效，适合先看看补什么。

zsh 必须用 `eval` 或落到 `fpath`，**`source <(met-share --print-completion zsh)` 不会注册**：生成的脚本只在 `$zsh_eval_context[-1] == eval`（或位于 `fpath` 被 autoload）时走 `compdef`，其余情况它假定自己被 `_met-share` 名字 autoload，只定义函数不登记。

### 9.2 持久安装

```bash
# bash：脚本自己就提示这个位置，写进 ~/.bashrc 即可
mkdir -p ~/.local/share/bash_completion
met-share --print-completion bash > ~/.local/share/bash_completion/met-share
echo 'source ~/.local/share/bash_completion/met-share' >> ~/.bashrc

# zsh
mkdir -p ~/.local/share/zsh_completion
met-share --print-completion zsh > ~/.local/share/zsh_completion/_met-share
echo 'fpath=(~/.local/share/zsh_completion $fpath)' >> ~/.zshrc
echo 'autoload -Uz compinit && compinit' >> ~/.zshrc   # 已有 compinit 就别重复加

# fish：路径是约定，不需要再 source
mkdir -p ~/.config/fish/completions
met-share --print-completion fish > ~/.config/fish/completions/met-share.fish

# tcsh
mkdir -p ~/.local/share/tcsh_completion
met-share --print-completion tcsh > ~/.local/share/tcsh_completion/met-share
echo 'source ~/.local/share/tcsh_completion/met-share' >> ~/.cshrc

# powershell
mkdir -p ~/.config/powershell/completions
met-share --print-completion powershell > ~/.config/powershell/completions/met-share.ps1
# 然后在 $PROFILE 里加一行： . ~/.config/powershell/completions/met-share.ps1
```

升级 met-share 后**不需要重新生成**：脚本里是选项名与 help 文本的静态表，shell 在 Tab 时读的是文件；`--help` 里新增的选项要等下次重新生成才补得上。想永远跟手，用上面的 `eval "$(met-share --print-completion bash)"` 形式——每次起 shell 都重新生成一份，代价是启动时多一次进程（约 80 ms）。

## 10. 与 SDK 的关系

CLI 直接构造 `MetShare`，**不走 `_sync` 同步门面**：门面的共享实例硬绑默认站点，而 CLI 必须尊重 `--base-url`；一次性进程也没有连接池可复用。

因此 `progress` 回调在 CLI 里是普通的同步函数，运行在 `asyncio.run` 的 loop 线程上——CLI 是单线程的，这一点与 SDK 文档中"回调在 loop 线程"的警告并不冲突。

## 11. 测试

```bash
uv run pytest tests/test_cli.py tests/test_history.py tests/test_completion.py -v
```

覆盖：五种模式的推断与冲突、输出项默认与顺序、`-e` 后缀换算、接收的三种落地、`-O` 撞文件、`--history` 格式与 200 条上限、历史写入失败降级、退出码、stdin 是终端时的提示与照常读取。

`tests/test_completion.py` 单独守补全：五种 shell 都能出脚本、未知 shell 是用法错误、脚本里出现**每一个** option string（防漂移）、`path`/`-o` 挂上了文件名补全、`bash -n` 语法通过，以及在 `tmp_path` 里 `source` 后手工驱动 `_shtab_met_share` 断言真实补全结果。

全部用 `tests/fake_clipbox.py`（`httpx2.MockTransport`），不联网。真实站点由 `MET_SHARE_LIVE=1` 的 live 测试单独覆盖。

